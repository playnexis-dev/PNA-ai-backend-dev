alter table public.arena_contact_events
  add column if not exists session_id uuid;

create unique index if not exists idx_arena_contact_events_session_unique
  on public.arena_contact_events (arena_id, event_type, session_id)
  where session_id is not null;

comment on column public.arena_contact_events.session_id is
  'Per-browser-tab session identifier used to deduplicate arena detail visits.';
