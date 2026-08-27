-- Database-side public arena search keeps list payloads compact and avoids
-- transferring the full arena catalogue to the API for every request.
create or replace function public.search_public_arenas(
  p_city text default null,
  p_sport text default null,
  p_latitude double precision default null,
  p_longitude double precision default null,
  p_radius_km double precision default 20,
  p_limit integer default 12,
  p_offset integer default 0
)
returns table (arena jsonb, total_count bigint)
language sql
stable
set search_path = ''
as $$
  with turf_data as (
    select
      turf.arena_id,
      jsonb_agg(
        jsonb_build_object(
          'id', turf.id,
          'arena_id', turf.arena_id,
          'name', turf.name,
          'sport', turf.sport,
          'price_per_slot', turf.price_per_slot,
          'size', turf.size,
          'flooring', turf.flooring,
          'capacity', turf.capacity,
          'status', turf.status,
          'is_active', turf.is_active,
          'metadata', turf.metadata
        ) order by turf.created_at
      ) as turfs
    from public.turfs as turf
    where turf.is_active = true and turf.status = 'active'
    group by turf.arena_id
  ),
  candidates as (
    select
      source.*,
      coalesce(turf_data.turfs, '[]'::jsonb) as turfs,
      case
        when p_latitude is not null and p_longitude is not null
          and source.latitude is not null and source.longitude is not null
        then 6371.0088 * acos(
          least(1.0, greatest(-1.0,
            cos(radians(p_latitude)) * cos(radians(source.latitude::double precision))
              * cos(radians(source.longitude::double precision) - radians(p_longitude))
            + sin(radians(p_latitude)) * sin(radians(source.latitude::double precision))
          ))
        )
        else null
      end as distance_km,
      nullif(lower(trim(p_city)), '') is not null
        and source.city_normalized = lower(trim(p_city)) as same_city
    from public.arenas as source
    left join turf_data on turf_data.arena_id = source.id
    where source.is_active = true
      and source.status = 'active'
      and (
        nullif(lower(trim(p_sport)), '') is null
        or lower(source.sport) = lower(trim(p_sport))
        or exists (
          select 1
          from public.turfs as matching_turf
          where matching_turf.arena_id = source.id
            and matching_turf.is_active = true
            and matching_turf.status = 'active'
            and (
              lower(matching_turf.sport) = lower(trim(p_sport))
              or exists (
                select 1
                from jsonb_array_elements_text(
                  coalesce(matching_turf.metadata -> 'sports', '[]'::jsonb)
                ) as supported_sport(value)
                where lower(trim(supported_sport.value)) = lower(trim(p_sport))
              )
            )
        )
      )
  ),
  filtered as (
    select *
    from candidates
    where
      (
        nullif(lower(trim(p_city)), '') is null
        and (p_latitude is null or distance_km <= p_radius_km)
      )
      or (
        nullif(lower(trim(p_city)), '') is not null
        and (same_city or distance_km <= p_radius_km)
      )
  ),
  ranked as (
    select
      filtered.*,
      count(*) over () as result_count,
      case
        when same_city then 'same_city'
        when distance_km is not null then 'nearby'
        else 'unranked'
      end as proximity_group
    from filtered
  )
  select
    jsonb_build_object(
      'id', ranked.id,
      'name', ranked.name,
      'sport', ranked.sport,
      'address', ranked.address,
      'city', ranked.city,
      'state', ranked.state,
      'country', ranked.country,
      'latitude', ranked.latitude,
      'longitude', ranked.longitude,
      'base_price', ranked.base_price,
      'price_unit', ranked.price_unit,
      'status', ranked.status,
      'is_active', ranked.is_active,
      'booking_enabled', ranked.booking_enabled,
      'rating', ranked.rating,
      'review_count', ranked.review_count,
      'amenities', ranked.amenities,
      'images', ranked.images,
      'metadata',
        (coalesce(ranked.metadata, '{}'::jsonb) - 'contact_number')
        || jsonb_build_object(
          'contact_number_masked',
          case
            when regexp_replace(coalesce(ranked.metadata ->> 'contact_number', ''), '\\D', '', 'g') = '' then ''
            else left(regexp_replace(ranked.metadata ->> 'contact_number', '\\D', '', 'g'), 4)
              || repeat('*', greatest(length(regexp_replace(ranked.metadata ->> 'contact_number', '\\D', '', 'g')) - 4, 0))
          end
        ),
      'created_at', ranked.created_at,
      'turfs', ranked.turfs,
      'distance_km', case when ranked.distance_km is null then null else round(ranked.distance_km::numeric, 1) end,
      'proximity_group', ranked.proximity_group,
      'location_incomplete', ranked.latitude is null or ranked.longitude is null,
      'nearest_turf_id', null
    ) as arena,
    ranked.result_count as total_count
  from ranked
  order by
    case when ranked.same_city and ranked.distance_km is not null then 0
         when ranked.same_city then 1
         when ranked.distance_km is not null then 2
         else 3 end,
    ranked.distance_km nulls last,
    ranked.rating desc,
    ranked.name
  limit least(greatest(p_limit, 1), 50)
  offset greatest(p_offset, 0);
$$;

grant execute on function public.search_public_arenas(text, text, double precision, double precision, double precision, integer, integer)
  to anon, authenticated, service_role;

-- Generate all missing rolling seven-day slots in one idempotent database
-- operation. Existing slots, owner overrides, and bookings are untouched.
create or replace function public.roll_forward_arena_slots(p_arena_id uuid default null)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
  inserted_count integer := 0;
begin
  with active_turfs as (
    select
      turf.id as turf_id,
      turf.arena_id,
      greatest(coalesce(turf.capacity, 1), 1) as capacity,
      coalesce(turf.price_per_slot, 0) as base_price,
      coalesce((turf.metadata ->> 'slot_window_minutes')::integer, 60) as duration,
      coalesce(turf.metadata -> 'peak_days', '[]'::jsonb) as peak_days,
      coalesce(turf.metadata -> 'discount_days', '[]'::jsonb) as discount_days,
      coalesce((turf.metadata ->> 'peak_surcharge')::numeric, 0) as peak_surcharge,
      coalesce((turf.metadata ->> 'discount_amount')::numeric, 0) as discount_amount,
      coalesce(turf.metadata -> 'disabled_slot_times', '[]'::jsonb) as disabled_times
    from public.turfs as turf
    join public.arenas as arena on arena.id = turf.arena_id
    where turf.is_active = true
      and turf.status = 'active'
      and arena.is_active = true
      and arena.status = 'active'
      and (p_arena_id is null or arena.id = p_arena_id)
  ),
  desired as (
    select
      active_turfs.*,
      target_day::date as slot_date,
      offset_minutes,
      (time '00:00' + make_interval(mins => offset_minutes))::time as start_time,
      case
        when offset_minutes + duration >= 1440 then time '23:59:59'
        else (time '00:00' + make_interval(mins => offset_minutes + duration))::time
      end as end_time
    from active_turfs
    cross join lateral generate_series(current_date, current_date + 6, interval '1 day') as target_day
    cross join lateral generate_series(0, 1439, greatest(least(active_turfs.duration, 1440), 1)) as offset_minutes
  ),
  inserted as (
    insert into public.arena_slots (
      arena_id, turf_id, slot_date, start_time, end_time, price,
      capacity, booked_count, status, metadata
    )
    select
      desired.arena_id,
      desired.turf_id,
      desired.slot_date,
      desired.start_time,
      desired.end_time,
      greatest(
        desired.base_price
        + case when exists (
            select 1 from jsonb_array_elements_text(desired.peak_days) as peak_day(value)
            where lower(trim(peak_day.value)) = lower(to_char(desired.slot_date, 'Dy'))
          ) then desired.peak_surcharge else 0 end
        - case when exists (
            select 1 from jsonb_array_elements_text(desired.discount_days) as discount_day(value)
            where lower(trim(discount_day.value)) = lower(to_char(desired.slot_date, 'Dy'))
          ) then desired.discount_amount else 0 end,
        0
      ),
      desired.capacity,
      0,
      case
        when desired.disabled_times ? (
          to_char(desired.start_time, 'HH24:MI') || '-' ||
          case when desired.end_time = time '23:59:59' then '24:00' else to_char(desired.end_time, 'HH24:MI') end
        ) then 'blocked'
        else 'active'
      end,
      jsonb_build_object('auto_generated', true, 'slot_window_minutes', desired.duration)
    from desired
    on conflict do nothing
    returning 1
  )
  select count(*) into inserted_count from inserted;

  return inserted_count;
end;
$$;

revoke all on function public.roll_forward_arena_slots(uuid) from public, anon, authenticated;
grant execute on function public.roll_forward_arena_slots(uuid) to service_role;
