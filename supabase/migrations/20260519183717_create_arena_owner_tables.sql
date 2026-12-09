/*
  # Arena Owner Management Schema

  ## Summary
  Creates all tables needed for arena owners to manage their venues, time slots,
  and track bookings and revenue through the PLAYNEXIS platform.

  ## New Tables

  ### 1. `owner_profiles`
  - Stores arena owner business profile details
  - Linked to auth.users via user_id
  - Fields: business name, phone, city, bio, avatar_url, verified status

  ### 2. `arenas`
  - Core arena listing with location, sport types, amenities, pricing
  - Linked to owner via owner_id (references auth.users)
  - Fields: name, description, sport, city, address, price_per_hour, images, amenities, status, rating

  ### 3. `arena_slots`
  - Time slot definitions for each arena (recurring weekly schedule)
  - Fields: arena_id, day_of_week (0-6), start_time, end_time, max_bookings, is_active

  ### 4. `bookings`
  - Individual booking records linking players to arena slots
  - Fields: arena_id, player_id, slot_date, start_time, end_time, sport, total_amount, status, add_ons, payment_method, reference_code

  ## Security
  - RLS enabled on all tables
  - Owners can only read/write their own arenas and see bookings for their arenas
  - Players can only see their own bookings
  - Arena listings are publicly readable (for discovery)
*/

-- =====================
-- 1. owner_profiles
-- =====================
CREATE TABLE IF NOT EXISTS owner_profiles (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid UNIQUE NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  business_name text NOT NULL DEFAULT '',
  phone text NOT NULL DEFAULT '',
  city text NOT NULL DEFAULT '',
  bio text NOT NULL DEFAULT '',
  avatar_url text,
  is_verified boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE owner_profiles ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Owners can view own profile"
  ON owner_profiles FOR SELECT
  TO authenticated
  USING (auth.uid() = user_id);

CREATE POLICY "Owners can insert own profile"
  ON owner_profiles FOR INSERT
  TO authenticated
  WITH CHECK (auth.uid() = user_id);

CREATE POLICY "Owners can update own profile"
  ON owner_profiles FOR UPDATE
  TO authenticated
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- =====================
-- 2. arenas
-- =====================
CREATE TABLE IF NOT EXISTS arenas (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  name text NOT NULL,
  description text NOT NULL DEFAULT '',
  sport text NOT NULL,
  city text NOT NULL,
  address text NOT NULL,
  latitude numeric(10, 7),
  longitude numeric(10, 7),
  price_per_hour numeric(10, 2) NOT NULL DEFAULT 0,
  images text[] NOT NULL DEFAULT '{}',
  amenities text[] NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive', 'pending')),
  rating numeric(3, 2) NOT NULL DEFAULT 0,
  total_reviews integer NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE arenas ENABLE ROW LEVEL SECURITY;

-- Public can read active arenas (for player discovery)
CREATE POLICY "Anyone can view active arenas"
  ON arenas FOR SELECT
  USING (status = 'active');

-- Owners can view all their own arenas (including inactive)
CREATE POLICY "Owners can view own arenas"
  ON arenas FOR SELECT
  TO authenticated
  USING (auth.uid() = owner_id);

CREATE POLICY "Owners can insert own arenas"
  ON arenas FOR INSERT
  TO authenticated
  WITH CHECK (auth.uid() = owner_id);

CREATE POLICY "Owners can update own arenas"
  ON arenas FOR UPDATE
  TO authenticated
  USING (auth.uid() = owner_id)
  WITH CHECK (auth.uid() = owner_id);

CREATE INDEX IF NOT EXISTS arenas_owner_id_idx ON arenas(owner_id);
CREATE INDEX IF NOT EXISTS arenas_city_idx ON arenas(city);
CREATE INDEX IF NOT EXISTS arenas_sport_idx ON arenas(sport);

-- =====================
-- 3. arena_slots
-- =====================
CREATE TABLE IF NOT EXISTS arena_slots (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  arena_id uuid NOT NULL REFERENCES arenas(id) ON DELETE CASCADE,
  day_of_week integer NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
  start_time time NOT NULL,
  end_time time NOT NULL,
  max_bookings integer NOT NULL DEFAULT 1,
  is_active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE arena_slots ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Anyone can view active slots"
  ON arena_slots FOR SELECT
  USING (is_active = true);

CREATE POLICY "Owners can view own arena slots"
  ON arena_slots FOR SELECT
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = arena_slots.arena_id
      AND arenas.owner_id = auth.uid()
    )
  );

CREATE POLICY "Owners can insert slots for own arenas"
  ON arena_slots FOR INSERT
  TO authenticated
  WITH CHECK (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = arena_slots.arena_id
      AND arenas.owner_id = auth.uid()
    )
  );

CREATE POLICY "Owners can update slots for own arenas"
  ON arena_slots FOR UPDATE
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = arena_slots.arena_id
      AND arenas.owner_id = auth.uid()
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = arena_slots.arena_id
      AND arenas.owner_id = auth.uid()
    )
  );

CREATE INDEX IF NOT EXISTS arena_slots_arena_id_idx ON arena_slots(arena_id);

-- =====================
-- 4. bookings
-- =====================
CREATE TABLE IF NOT EXISTS bookings (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  arena_id uuid NOT NULL REFERENCES arenas(id) ON DELETE RESTRICT,
  player_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE RESTRICT,
  slot_date date NOT NULL,
  start_time time NOT NULL,
  end_time time NOT NULL,
  sport text NOT NULL,
  total_amount numeric(10, 2) NOT NULL DEFAULT 0,
  platform_fee numeric(10, 2) NOT NULL DEFAULT 40,
  add_ons jsonb NOT NULL DEFAULT '[]',
  payment_method text NOT NULL DEFAULT 'UPI',
  status text NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'completed', 'cancelled', 'pending')),
  reference_code text UNIQUE NOT NULL,
  notes text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE bookings ENABLE ROW LEVEL SECURITY;

-- Players can see their own bookings
CREATE POLICY "Players can view own bookings"
  ON bookings FOR SELECT
  TO authenticated
  USING (auth.uid() = player_id);

-- Players can insert their own bookings
CREATE POLICY "Players can insert own bookings"
  ON bookings FOR INSERT
  TO authenticated
  WITH CHECK (auth.uid() = player_id);

-- Players can update (cancel) their own bookings
CREATE POLICY "Players can update own bookings"
  ON bookings FOR UPDATE
  TO authenticated
  USING (auth.uid() = player_id)
  WITH CHECK (auth.uid() = player_id);

-- Arena owners can view bookings for their arenas
CREATE POLICY "Owners can view bookings for own arenas"
  ON bookings FOR SELECT
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = bookings.arena_id
      AND arenas.owner_id = auth.uid()
    )
  );

-- Arena owners can update booking status (confirm/complete/cancel)
CREATE POLICY "Owners can update bookings for own arenas"
  ON bookings FOR UPDATE
  TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = bookings.arena_id
      AND arenas.owner_id = auth.uid()
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1 FROM arenas
      WHERE arenas.id = bookings.arena_id
      AND arenas.owner_id = auth.uid()
    )
  );

CREATE INDEX IF NOT EXISTS bookings_arena_id_idx ON bookings(arena_id);
CREATE INDEX IF NOT EXISTS bookings_player_id_idx ON bookings(player_id);
CREATE INDEX IF NOT EXISTS bookings_slot_date_idx ON bookings(slot_date);
CREATE INDEX IF NOT EXISTS bookings_status_idx ON bookings(status);
