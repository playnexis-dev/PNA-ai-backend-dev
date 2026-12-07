alter table public.arena_imports add column if not exists image_rows jsonb not null default '[]';
create table if not exists public.media_imports (
 id uuid primary key default gen_random_uuid(), admin_user_id uuid not null references auth.users(id),
 arena_import_id uuid references public.arena_imports(id), filename text not null,
 warnings jsonb not null default '[]', created_at timestamptz not null default now(),
 expires_at timestamptz not null default now() + interval '24 hours', cleaned_at timestamptz
);
create table if not exists public.media_import_items (
 id uuid primary key default gen_random_uuid(), batch_id uuid not null references public.media_imports(id) on delete cascade,
 ordinal integer not null, source jsonb not null, arena_id uuid references public.arenas(id) on delete set null,
 turf_id uuid references public.turfs(id) on delete set null, fingerprint text, byte_size integer,
 display_order integer, target_key text not null, status text not null default 'ready', message text not null default '',
 public_url text, variant jsonb, unique(batch_id, ordinal),
 constraint media_item_status check(status in ('ready','invalid','failed','skipped','complete'))
);
alter table public.media_imports enable row level security;
alter table public.media_import_items enable row level security;
revoke all on public.media_imports, public.media_import_items from public, anon, authenticated;
grant all on public.media_imports, public.media_import_items to service_role;
create index if not exists media_imports_admin_idx on public.media_imports(admin_user_id, created_at desc);
create index if not exists media_import_items_batch_idx on public.media_import_items(batch_id, ordinal);
insert into storage.buckets(id, name, public, file_size_limit, allowed_mime_types)
values ('arena-import-staging', 'arena-import-staging', false, 8388608, array['image/jpeg','image/png','image/webp'])
on conflict(id) do update set public=false, file_size_limit=8388608, allowed_mime_types=excluded.allowed_mime_types;
-- Prevent broad pre-existing Storage policies from exposing staging objects.
-- Signed uploads are scoped by Storage's token handler; backend operations use service_role.
drop policy if exists "Private arena import staging" on storage.objects;
create policy "Private arena import staging" on storage.objects as restrictive for all to anon, authenticated
using (bucket_id <> 'arena-import-staging') with check (bucket_id <> 'arena-import-staging');

-- Service-role only. Callers must authorize the actor before invoking this shared primitive.
drop function if exists public.append_gallery_media(uuid,uuid,text,jsonb,text);
create or replace function public.append_gallery_media(p_arena_id uuid, p_turf_id uuid, p_url text, p_variant jsonb, p_kind text default 'image', p_owner_id uuid default null)
returns jsonb language plpgsql security definer set search_path='' as $$
declare gallery jsonb; meta jsonb; result jsonb;
begin
 if p_kind not in ('image','video') then raise exception 'Unsupported media'; end if;
 if p_turf_id is null then
   select coalesce(images,'[]'), coalesce(metadata,'{}') into gallery,meta from public.arenas where id=p_arena_id and (p_owner_id is null or owner_id=p_owner_id) for update;
 else
   select coalesce(media,'[]'), coalesce(metadata,'{}') into gallery,meta from public.turfs where id=p_turf_id and arena_id=p_arena_id and (p_owner_id is null or owner_id=p_owner_id) for update;
 end if;
 if not found then raise exception 'Gallery no longer exists'; end if;
 if not gallery ? p_url then
   if p_turf_id is not null and p_kind='image' and
      (select count(*) from jsonb_array_elements_text(gallery) u where u !~* '\.(mp4|mov|webm|m4v)(\?|$)') >= 5 then
       raise exception 'A turf can have up to 5 photos';
   end if;
   if p_turf_id is not null and p_kind='video' and
      exists(select 1 from jsonb_array_elements_text(gallery) u where u ~* '\.(mp4|mov|webm|m4v)(\?|$)') then
       raise exception 'A turf can have only 1 video';
   end if;
   gallery := gallery || jsonb_build_array(p_url);
 end if;
 if p_variant is not null and p_variant <> '{}'::jsonb then
   meta := jsonb_set(meta, '{media_variants}', coalesce(meta->'media_variants','{}') || jsonb_build_object(p_url,p_variant));
 end if;
 if p_turf_id is null then
   update public.arenas set images=gallery, metadata=meta where id=p_arena_id returning to_jsonb(arenas.*) into result;
 else
   update public.turfs set media=gallery, metadata=meta where id=p_turf_id returning to_jsonb(turfs.*) into result;
 end if;
 return result;
end $$;
revoke all on function public.append_gallery_media(uuid,uuid,text,jsonb,text,uuid) from public,anon,authenticated;
grant execute on function public.append_gallery_media(uuid,uuid,text,jsonb,text,uuid) to service_role;

create or replace function public.finalize_media_import(p_item_id uuid,p_admin_id uuid,p_url text,p_variant jsonb)
returns jsonb language plpgsql security definer set search_path='' as $$
declare item public.media_import_items%rowtype; batch public.media_imports%rowtype; gallery jsonb; sorted jsonb; batch_urls jsonb; cover text;
begin
 if not exists(select 1 from public.admins where user_id=p_admin_id and status='active') then raise exception 'Active admin required'; end if;
 select * into item from public.media_import_items where id=p_item_id for update;
 if not found then raise exception 'Photo not found'; end if;
 select * into batch from public.media_imports where id=item.batch_id and admin_user_id=p_admin_id;
 if not found then raise exception 'Import not found'; end if;
 if item.status='complete' then return to_jsonb(item); end if;
 if batch.expires_at <= now() or item.status='invalid' or item.arena_id is null then raise exception 'Preview expired or destination unavailable'; end if;
 if nullif(item.source->'values'->>'Turf Reference','') is not null and item.turf_id is null then raise exception 'Turf no longer exists'; end if;
 perform public.append_gallery_media(item.arena_id,item.turf_id,p_url,p_variant,'image');
 update public.media_import_items set status='complete',message='Photo added.',public_url=p_url,variant=p_variant where id=item.id returning * into item;
 -- Retry of an earlier skipped image restores batch ordering without replacing the current cover.
 if item.turf_id is null then select images into gallery from public.arenas where id=item.arena_id;
 else select media into gallery from public.turfs where id=item.turf_id; end if;
 select coalesce(jsonb_agg(public_url order by display_order,ordinal),'[]') into batch_urls from public.media_import_items
 where batch_id=item.batch_id and target_key=item.target_key and status='complete' and gallery ? public_url;
 cover := gallery->>0;
 select coalesce(jsonb_agg(value order by ord),'[]') into sorted from jsonb_array_elements(gallery) with ordinality as elements(value,ord) where not batch_urls ? (value #>> '{}');
 if batch_urls ? cover then sorted := jsonb_build_array(cover) || sorted; end if;
 select sorted || coalesce(jsonb_agg(value order by ord),'[]') into sorted from jsonb_array_elements(batch_urls) with ordinality as elements(value,ord) where value #>> '{}' is distinct from cover;
 if item.turf_id is null then update public.arenas set images=sorted where id=item.arena_id;
 else update public.turfs set media=sorted where id=item.turf_id; end if;
 insert into public.admin_audit_logs(admin_user_id,action,entity_type,entity_id,after_data)
 values(p_admin_id,'arena.photo_bulk_uploaded',case when item.turf_id is null then 'arena' else 'turf' end,
 coalesce(item.turf_id,item.arena_id)::text,jsonb_build_object('import_id',batch.id,'item_id',item.id,'url',p_url));
 return to_jsonb(item);
end $$;
revoke all on function public.finalize_media_import(uuid,uuid,text,jsonb) from public,anon,authenticated;
grant execute on function public.finalize_media_import(uuid,uuid,text,jsonb) to service_role;

-- Persist exact reference mappings for photo imports.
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
    turf_ids jsonb := '{}'::jsonb;
    turf_index integer := 0;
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
            turf_ids := turf_ids || jsonb_build_object(g -> 'turf_rows' -> turf_index -> 'values' ->> 'Turf Reference', turf_uuid);
            turf_index := turf_index + 1;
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
        result := g || jsonb_build_object('status', 'created', 'arena_id', arena_uuid, 'turf_ids', turf_ids, 'message', 'Created inactive. Review the arena before activating it.');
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
