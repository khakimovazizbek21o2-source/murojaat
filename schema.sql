-- =====================================================================
-- TIFT murojaatlar — Supabase sxemasi
-- Supabase → SQL Editor → New query → shuni to'liq joylab, "Run" bosing.
-- =====================================================================

create table if not exists public.murojaatlar (
  id                bigint generated always as identity primary key,
  uid               text        not null check (char_length(uid) between 16 and 64),
  name              text        not null check (char_length(name)  between 3 and 80),
  kurs              text        not null check (char_length(kurs)  between 1 and 30),
  phone             text        not null check (phone ~ '^[0-9]{9}$'),
  sec               text        not null check (sec in ('TTJ','Bino','Lost')),
  place             text        not null check (char_length(place) between 1 and 100),
  cat               text        not null check (char_length(cat)   between 1 and 60),
  kind              text        not null default '' check (char_length(kind) <= 40),
  room              text        not null default '' check (char_length(room) <= 100),
  subj              text        not null check (char_length(subj)  between 5 and 150),
  descr             text        not null check (char_length(descr) between 10 and 2000),
  photo             text,                              -- data:image/jpeg;base64,...
  has_photo         boolean generated always as (photo is not null) stored,
  status            text        not null default 'Yangi'
                    check (status in ('Yangi','Jarayonda','Hal qilindi')),
  note              text        not null default '' check (char_length(note) <= 500),
  complaint_history jsonb       not null default '[]'::jsonb,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now()
);

create index if not exists murojaatlar_uid_idx    on public.murojaatlar (uid, id desc);
create index if not exists murojaatlar_status_idx on public.murojaatlar (status, id desc);

-- Xavfsizlik: jadvalga faqat service_role (Render serveri) kira oladi.
-- RLS yoqilgan va hech qanday policy yo'q => anon/authenticated kalitlar bilan hech narsa o'qilmaydi.
alter table public.murojaatlar enable row level security;
revoke all on public.murojaatlar from anon, authenticated;

-- Holat va izohni atomik yangilash (holat o'zgarsa tarixga yoziladi)
create or replace function public.murojaat_yangila(
  p_id bigint, p_status text default null, p_note text default null)
returns jsonb
language plpgsql security definer set search_path = public as $$
declare r public.murojaatlar;
begin
  if p_status is not null and p_status not in ('Yangi','Jarayonda','Hal qilindi') then
    raise exception 'noto''g''ri holat';
  end if;

  update public.murojaatlar m set
    status = coalesce(p_status, m.status),
    note   = coalesce(p_note, m.note),
    complaint_history = case
      when p_status is not null and p_status is distinct from m.status
      then m.complaint_history || jsonb_build_array(jsonb_build_object(
             'status', p_status,
             'at', to_char(now() at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')))
      else m.complaint_history end,
    updated_at = now()
  where m.id = p_id
  returning m.* into r;

  if not found then return null; end if;
  return to_jsonb(r) - 'photo';
end $$;

-- Admin panel statistikasi
create or replace function public.murojaat_statistika()
returns table (status text, sec text, n int)
language sql security definer set search_path = public as $$
  select status, sec, count(*)::int from public.murojaatlar group by status, sec;
$$;

revoke all on function public.murojaat_yangila(bigint, text, text) from public, anon, authenticated;
revoke all on function public.murojaat_statistika()               from public, anon, authenticated;
grant execute on function public.murojaat_yangila(bigint, text, text) to service_role;
grant execute on function public.murojaat_statistika()               to service_role;
