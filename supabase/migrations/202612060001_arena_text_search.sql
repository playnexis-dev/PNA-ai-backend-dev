-- Database-side public arena search keeps list payloads compact and avoids
-- transferring the full arena catalogue to the API for every request.
create or replace function public.search_public_arenas_text(
  p_city text default null,
  p_sport text default null,
  p_latitude double precision default null,
  p_longitude double precision default null,
  p_radius_km double precision default 20,
  p_limit integer default 12,
  p_offset integer default 0,
  p_query text default null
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
        nullif(trim(p_query), '') is null
        or exists (
          select 1
          from (values (source.name), (source.sport), (source.city), (source.address)) as field(value)
          where strpos(lower(coalesce(field.value, '')), lower(trim(p_query))) > 0
        )
        or exists (
          select 1
          from jsonb_array_elements_text(coalesce(to_jsonb(source.amenities), '[]'::jsonb)) as amenity(value)
          where strpos(lower(amenity.value), lower(trim(p_query))) > 0
        )
        or exists (
          select 1
          from jsonb_array_elements(coalesce(turf_data.turfs, '[]'::jsonb)) as turf(value)
          where strpos(lower(coalesce(turf.value ->> 'name', '')), lower(trim(p_query))) > 0
             or strpos(lower(coalesce(turf.value ->> 'sport', '')), lower(trim(p_query))) > 0
             or exists (
               select 1
               from jsonb_array_elements_text(coalesce(turf.value -> 'metadata' -> 'sports', '[]'::jsonb)) as supported(value)
               where strpos(lower(supported.value), lower(trim(p_query))) > 0
             )
        )
      )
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
    ranked.name,
    ranked.id
  limit least(greatest(p_limit, 1), 50)
  offset greatest(p_offset, 0);
$$;

grant execute on function public.search_public_arenas_text(text, text, double precision, double precision, double precision, integer, integer, text)
  to anon, authenticated, service_role;

