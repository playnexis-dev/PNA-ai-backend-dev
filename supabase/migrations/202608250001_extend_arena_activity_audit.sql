alter table public.arena_contact_events
  drop constraint if exists arena_contact_events_event_type_check;

alter table public.arena_contact_events
  add constraint arena_contact_events_event_type_check
  check (event_type in (
    'view_arena_details',
    'view_number',
    'whatsapp',
    'direction_check'
  ));

create index if not exists idx_arena_contact_events_type_created
  on public.arena_contact_events (event_type, created_at desc);

comment on table public.arena_contact_events is
  'Arena engagement audit events for authenticated users and anonymous browser sessions.';
