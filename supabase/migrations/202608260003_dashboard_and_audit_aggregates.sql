-- Exact dashboard and audit totals without transferring complete tables to FastAPI.

create or replace function public.player_dashboard_summary()
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  with current_player as (
    select player.id
    from public.players as player
    where player.user_id = auth.uid()
  ), booking_totals as (
    select
      count(*) as total_bookings,
      count(*) filter (where booking.status in ('pending', 'confirmed')) as upcoming_bookings,
      count(*) filter (where booking.status = 'completed') as completed_bookings,
      coalesce(sum(booking.total_amount), 0) as total_spent
    from public.bookings as booking
    join current_player on current_player.id = booking.player_id
  ), notification_totals as (
    select count(*) as unread_notifications
    from public.notifications as notification
    where notification.user_id = auth.uid()
      and notification.role = 'player'
      and notification.is_read = false
  )
  select jsonb_build_object(
    'total_bookings', booking_totals.total_bookings,
    'upcoming_bookings', booking_totals.upcoming_bookings,
    'completed_bookings', booking_totals.completed_bookings,
    'total_spent', booking_totals.total_spent,
    'unread_notifications', notification_totals.unread_notifications
  )
  from booking_totals cross join notification_totals;
$$;

create or replace function public.owner_dashboard_summary()
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  with current_owner as (
    select owner.id
    from public.owners as owner
    where owner.user_id = auth.uid()
  ), arena_totals as (
    select
      count(*) as total_arenas,
      count(*) filter (where arena.is_active = true and arena.status = 'active') as active_arenas
    from public.arenas as arena
    join current_owner on current_owner.id = arena.owner_id
  ), booking_totals as (
    select
      count(*) as total_bookings,
      count(*) filter (where booking.status = 'pending') as pending_bookings,
      count(*) filter (where booking.status = 'confirmed') as confirmed_bookings,
      count(*) filter (where booking.status = 'completed') as completed_bookings
    from public.bookings as booking
    join current_owner on current_owner.id = booking.owner_id
  ), payment_totals as (
    select coalesce(sum(payment.amount) filter (where payment.status = 'success'), 0) as total_revenue
    from public.payments as payment
    join public.bookings as booking on booking.id = payment.booking_id
    join current_owner on current_owner.id = booking.owner_id
  ), notification_totals as (
    select count(*) as unread_notifications
    from public.notifications as notification
    where notification.user_id = auth.uid()
      and notification.role = 'owner'
      and notification.is_read = false
  )
  select jsonb_build_object(
    'total_arenas', arena_totals.total_arenas,
    'active_arenas', arena_totals.active_arenas,
    'total_bookings', booking_totals.total_bookings,
    'pending_bookings', booking_totals.pending_bookings,
    'confirmed_bookings', booking_totals.confirmed_bookings,
    'completed_bookings', booking_totals.completed_bookings,
    'total_revenue', payment_totals.total_revenue,
    'unread_notifications', notification_totals.unread_notifications
  )
  from arena_totals
  cross join booking_totals
  cross join payment_totals
  cross join notification_totals;
$$;

create or replace function public.owner_arena_performance()
returns table (arena_id uuid, booking_count bigint, revenue numeric)
language sql
stable
security definer
set search_path = ''
as $$
  with current_owner as (
    select owner.id
    from public.owners as owner
    where owner.user_id = auth.uid()
  )
  select
    arena.id as arena_id,
    count(distinct booking.id) as booking_count,
    coalesce(sum(payment.amount) filter (where payment.status = 'success'), 0) as revenue
  from public.arenas as arena
  join current_owner on current_owner.id = arena.owner_id
  left join public.bookings as booking on booking.arena_id = arena.id
  left join public.payments as payment on payment.booking_id = booking.id
  group by arena.id;
$$;

create or replace function public.admin_dashboard_summary()
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  with allowed as (
    select 1
    from public.user_roles as role
    join public.admins as admin on admin.user_id = role.user_id
    where role.user_id = auth.uid() and role.role = 'admin' and admin.status = 'active'
  ), arena_totals as (
    select
      count(*) as total_arenas,
      count(*) filter (where arena.is_active = true and arena.status = 'active') as active_arenas
    from public.arenas as arena, allowed
  ), booking_totals as (
    select
      count(*) as total_bookings,
      count(*) filter (where booking.status = 'pending') as pending_bookings,
      count(*) filter (where booking.status = 'confirmed') as confirmed_bookings,
      count(*) filter (where booking.status = 'completed') as completed_bookings,
      coalesce(sum(booking.total_amount) filter (where booking.payment_status = 'paid'), 0) as total_revenue
    from public.bookings as booking, allowed
  )
  select jsonb_build_object(
    'total_arenas', arena_totals.total_arenas,
    'active_arenas', arena_totals.active_arenas,
    'total_bookings', booking_totals.total_bookings,
    'pending_bookings', booking_totals.pending_bookings,
    'confirmed_bookings', booking_totals.confirmed_bookings,
    'completed_bookings', booking_totals.completed_bookings,
    'total_revenue', booking_totals.total_revenue,
    'unread_notifications', 0
  )
  from arena_totals cross join booking_totals;
$$;

create or replace function public.arena_activity_summary(
  p_event_type text default null,
  p_actor_type text default 'all',
  p_arena_id uuid default null,
  p_search text default null,
  p_date_from date default null,
  p_date_to date default null
)
returns table (event_type text, event_count bigint)
language sql
stable
security definer
set search_path = ''
as $$
  select event.event_type, count(*) as event_count
  from public.arena_contact_events as event
  where (p_event_type is null or event.event_type = p_event_type)
    and (p_actor_type <> 'authenticated' or event.user_id is not null)
    and (p_actor_type <> 'guest' or event.user_id is null)
    and (p_arena_id is null or event.arena_id = p_arena_id)
    and (nullif(trim(p_search), '') is null or event.arena_name ilike '%' || trim(p_search) || '%')
    and (p_date_from is null or event.created_at >= p_date_from::timestamptz)
    and (p_date_to is null or event.created_at < (p_date_to + 1)::timestamptz)
    and exists (
      select 1
      from public.user_roles as role
      join public.admins as admin on admin.user_id = role.user_id
      where role.user_id = auth.uid() and role.role = 'admin' and admin.status = 'active'
    )
  group by event.event_type;
$$;

grant execute on function public.player_dashboard_summary() to authenticated;
grant execute on function public.owner_dashboard_summary() to authenticated;
grant execute on function public.owner_arena_performance() to authenticated;
grant execute on function public.admin_dashboard_summary() to authenticated;
grant execute on function public.arena_activity_summary(text, text, uuid, text, date, date) to authenticated, service_role;

create index if not exists idx_arena_contact_events_event_created
  on public.arena_contact_events (event_type, created_at desc);

create index if not exists idx_arena_contact_events_arena_created
  on public.arena_contact_events (arena_id, created_at desc);
