CREATE TABLE IF NOT EXISTS public.requests (
    id uuid PRIMARY KEY,
    subject text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
