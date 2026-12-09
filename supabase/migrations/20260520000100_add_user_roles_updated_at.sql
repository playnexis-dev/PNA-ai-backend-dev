ALTER TABLE public.user_roles
  ADD COLUMN IF NOT EXISTS updated_at timestamptz;