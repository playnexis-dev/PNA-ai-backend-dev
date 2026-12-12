-- Arena detail embeds reviews and their authors. Keep profile reads subject to
-- the existing player policies and expose only columns needed for the join.
grant select on public.reviews to anon, authenticated;
grant select (id, full_name, avatar_url) on public.players to anon;
alter policy "Admins can read player profiles" on public.players to authenticated;
alter policy "Admins manage all reviews" on public.reviews to authenticated;

-- Public slot reads and server-side availability maintenance use different roles.
grant select on public.arena_slots to anon, authenticated;
alter policy "Owners manage own arena slots" on public.arena_slots to authenticated;
alter policy "Admins manage all arena slots" on public.arena_slots to authenticated;
grant select on public.turfs, public.arena_maintenance_windows to service_role;
grant select, insert, update on public.arena_slots to service_role;
