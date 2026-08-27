-- Performance-safe auth context lookup and indexes used by list/dashboard APIs.
-- This migration is idempotent and does not remove or rewrite business data.

create or replace function public.get_my_auth_context()
returns jsonb
language plpgsql
security definer
set search_path = public, auth
as $$
declare
  v_user auth.users%rowtype;
  v_role text;
  v_profile jsonb;
  v_email_verified boolean;
begin
  select * into v_user
  from auth.users
  where id = auth.uid();

  if not found then
    return null;
  end if;

  select role into v_role
  from public.user_roles
  where user_id = v_user.id;

  if v_role = 'player' then
    select to_jsonb(profile) into v_profile
    from public.players profile
    where profile.user_id = v_user.id;
  elsif v_role = 'owner' then
    select to_jsonb(profile) into v_profile
    from public.owners profile
    where profile.user_id = v_user.id;
  elsif v_role = 'admin' then
    select to_jsonb(profile) into v_profile
    from public.admins profile
    where profile.user_id = v_user.id;
  end if;

  select coalesce(
    exists(
      select 1
      from public.email_verifications verification
      where verification.user_id = v_user.id
        and verification.verified_at is not null
    ),
    false
  ) or v_user.email_confirmed_at is not null
  into v_email_verified;

  return jsonb_build_object(
    'user_id', v_user.id,
    'email', v_user.email,
    'user_metadata', coalesce(v_user.raw_user_meta_data, '{}'::jsonb),
    'email_confirmed_at', v_user.email_confirmed_at,
    'role', v_role,
    'profile', v_profile,
    'email_verified', coalesce(v_email_verified, false)
  );
end;
$$;

revoke all on function public.get_my_auth_context() from public;
grant execute on function public.get_my_auth_context() to authenticated;

-- Keep normalized city filtering indexable for Admin and public discovery.
-- Existing projects may only have the expression index from the location migration.
alter table public.arenas
  add column if not exists city_normalized text
  generated always as (lower(btrim(city))) stored;

create index if not exists idx_arenas_public_listing
  on public.arenas (is_active, status, city_normalized, created_at desc);

create index if not exists idx_turfs_arena_active
  on public.turfs (arena_id, is_active, status);

create index if not exists idx_arena_slots_turf_day_status_time
  on public.arena_slots (arena_id, turf_id, slot_date, status, start_time);

create index if not exists idx_bookings_player_status_date
  on public.bookings (player_id, status, booking_date desc);

create index if not exists idx_bookings_owner_status_date
  on public.bookings (owner_id, status, booking_date desc);

create index if not exists idx_reviews_arena_created
  on public.reviews (arena_id, created_at desc);

create index if not exists idx_notifications_user_role_created
  on public.notifications (user_id, role, created_at desc);
