-- Preview storage is server-only. Each commit is one atomic arena group.
create table if not exists public.arena_imports (
    id uuid primary key default gen_random_uuid(),
    admin_user_id uuid not null references auth.users(id) on delete cascade,
    filename text not null,
    groups jsonb not null,
    created_at timestamptz not null default now(),
    expires_at timestamptz not null default (now() + interval '24 hours')
);
alter table public.arena_imports enable row level security;
revoke all on public.arena_imports from anon, authenticated;
grant all on public.arena_imports to service_role;
create index if not exists arena_imports_admin_created_idx on public.arena_imports(admin_user_id, created_at desc);

create or replace function public.commit_arena_import(p_import_id uuid, p_group_index integer, p_admin_user_id uuid)
returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
    batch public.arena_imports%rowtype;
    g jsonb;
    a jsonb;
    t jsonb;
    arena_uuid uuid;
    turf_uuid uuid;
    owner_uuid uuid;
    result jsonb;
    failure_message text;
begin
    if not exists(select 1 from public.admins where user_id = p_admin_user_id and status = 'active') then
        raise exception 'Active admin access required';
    end if;
    select * into batch from public.arena_imports
        where id = p_import_id and admin_user_id = p_admin_user_id for update;
    if not found then raise exception 'Import not found'; end if;
    if p_group_index < 0 or p_group_index >= jsonb_array_length(batch.groups) then
        raise exception 'Import group not found';
    end if;
    g := batch.groups -> p_group_index;
    if g ->> 'status' = 'created' then return g; end if;
    if batch.expires_at <= now() then raise exception 'Preview expired. Upload the workbook again.'; end if;
    if g ->> 'status' not in ('ready', 'failed') or g -> 'payload' = 'null'::jsonb then
        raise exception 'Correct this group before importing';
    end if;
    -- The exception block is a subtransaction: any failure removes all writes for this group.
    begin
        a := g -> 'payload' -> 'arena';
        owner_uuid := (a ->> 'owner_id')::uuid;
        perform 1 from public.owners where id = owner_uuid
            and lower(trim(email)) = lower(trim(g -> 'arena_rows' -> 0 -> 'values' ->> 'Owner Email')) for share;
        if not found then
            raise exception using errcode = 'P0002', message = 'The assigned owner no longer matches. Download corrections, choose an existing owner email, and upload again.';
        end if;
        -- Serializes competing import previews for the same venue without locking unrelated venues.
        perform pg_advisory_xact_lock(hashtextextended(g ->> 'duplicate_key', 0));
        if exists(select 1 from public.arenas x where x.owner_id = owner_uuid
            and lower(regexp_replace(trim(x.name), '\s+', ' ', 'g')) = lower(regexp_replace(trim(a ->> 'name'), '\s+', ' ', 'g'))
            and lower(regexp_replace(trim(x.address), '\s+', ' ', 'g')) = lower(regexp_replace(trim(a ->> 'address'), '\s+', ' ', 'g'))
            and lower(regexp_replace(trim(x.city), '\s+', ' ', 'g')) = lower(regexp_replace(trim(a ->> 'city'), '\s+', ' ', 'g'))) then
            raise exception using errcode = 'P0002', message = 'This arena already exists for that owner, name, address and city. Remove it from the upload or correct its details.';
        end if;
        insert into public.arenas(owner_id, name, sport, description, address, city, state, country,
            latitude, longitude, base_price, price_unit, status, is_active, booking_enabled,
            management_mode, amenities, images, metadata)
        values(owner_uuid, a ->> 'name', a ->> 'sport', a ->> 'description', a ->> 'address', a ->> 'city',
            a ->> 'state', a ->> 'country', (a ->> 'latitude')::numeric, (a ->> 'longitude')::numeric,
            (a ->> 'base_price')::numeric, 'slot', 'inactive', false, true, a ->> 'management_mode',
            a -> 'amenities', '[]'::jsonb, a -> 'metadata') returning id into arena_uuid;
        for t in select value from jsonb_array_elements(g -> 'payload' -> 'turfs') loop
            insert into public.turfs(arena_id, owner_id, name, sport, price_per_slot, size, flooring,
                capacity, status, is_active, media, metadata)
            values(arena_uuid, owner_uuid, t ->> 'name', t ->> 'sport', (t ->> 'price_per_slot')::numeric,
                t ->> 'size', t ->> 'flooring', (t ->> 'capacity')::integer, 'active', true, '[]'::jsonb,
                t -> 'metadata') returning id into turf_uuid;
            insert into public.arena_slots(arena_id, turf_id, slot_date, start_time, end_time,
                price, capacity, booked_count, status, metadata)
            select arena_uuid, turf_uuid, day_value::date,
                (time '00:00' + make_interval(mins => offset_value))::time,
                case when offset_value + duration >= 1440 then time '23:59:59'
                    else (time '00:00' + make_interval(mins => offset_value + duration))::time end,
                greatest(0, (t ->> 'price_per_slot')::numeric
                    + case when exists(select 1 from jsonb_array_elements_text(t -> 'metadata' -> 'peak_days') d
                        where lower(d) = lower(to_char(day_value, 'Dy'))) then (t -> 'metadata' ->> 'peak_surcharge')::numeric else 0 end
                    - case when exists(select 1 from jsonb_array_elements_text(t -> 'metadata' -> 'discount_days') d
                        where lower(d) = lower(to_char(day_value, 'Dy'))) then (t -> 'metadata' ->> 'discount_amount')::numeric else 0 end),
                (t ->> 'capacity')::integer, 0,
                case when (t -> 'metadata' -> 'disabled_slot_times') ? (
                    to_char((time '00:00' + make_interval(mins => offset_value)), 'HH24:MI') || '-' ||
                    case when offset_value + duration >= 1440 then '24:00'
                        else to_char((time '00:00' + make_interval(mins => offset_value + duration)), 'HH24:MI') end)
                    then 'blocked' else 'active' end,
                jsonb_build_object('auto_generated', true, 'slot_window_minutes', duration)
            from generate_series(current_date, current_date + 6, interval '1 day') day_value
            cross join lateral (select (t -> 'metadata' ->> 'slot_window_minutes')::integer as duration) config
            cross join lateral generate_series(0, 1439, duration) offset_value;
        end loop;
        insert into public.admin_audit_logs(admin_user_id, action, entity_type, entity_id, after_data)
            values(p_admin_user_id, 'arena.bulk_imported', 'arena', arena_uuid::text,
                jsonb_build_object('import_id', p_import_id, 'reference', g ->> 'reference', 'owner_id', owner_uuid,
                    'turf_count', jsonb_array_length(g -> 'payload' -> 'turfs'), 'management_mode', a ->> 'management_mode'));
        result := g || jsonb_build_object('status', 'created', 'arena_id', arena_uuid, 'message', 'Created inactive. Review the arena before activating it.');
    exception
        when sqlstate 'P0002' then
            get stacked diagnostics failure_message = message_text;
            result := g || jsonb_build_object('status', 'failed', 'message', failure_message);
        when others then
            -- Do not send raw database errors or personal data to the browser.
            result := g || jsonb_build_object('status', 'failed', 'message', 'This arena could not be saved. No records were created for this group. Retry; if it fails again, ask support to check the import.', 'error_code', sqlstate);
    end;
    update public.arena_imports set groups = jsonb_set(groups, array[p_group_index::text], result) where id = p_import_id;
    return result;
end;
$$;
revoke all on function public.commit_arena_import(uuid, integer, uuid) from public, anon, authenticated;
grant execute on function public.commit_arena_import(uuid, integer, uuid) to service_role;
