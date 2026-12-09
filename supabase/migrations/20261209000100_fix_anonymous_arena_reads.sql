GRANT SELECT ON TABLE public.arenas TO anon;

ALTER POLICY "Owners manage own arenas"
  ON public.arenas TO authenticated;

ALTER POLICY "Admins manage all arenas"
  ON public.arenas TO authenticated;