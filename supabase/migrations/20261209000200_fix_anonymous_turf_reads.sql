ALTER POLICY "Owners manage own turfs"
  ON public.turfs TO authenticated;

ALTER POLICY "Admins manage all turfs"
  ON public.turfs TO authenticated;

GRANT SELECT ON TABLE public.turfs TO anon;
