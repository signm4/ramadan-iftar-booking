create table public.mosques (
    id uuid primary key default gen_random_uuid(),
    slug text not null unique check (slug ~ '^[A-Za-z0-9-]+$'),
    name text not null,
    active boolean not null default false,
    settings jsonb not null default '{}'
);

create table public.mosque_admins (
    mosque_id uuid not null references public.mosques,
    user_id uuid not null references auth.users on delete cascade,
    primary key (mosque_id, user_id)
);
create index mosque_admins_user_idx on public.mosque_admins (user_id);

create table public.mosque_applications (
    id uuid primary key default gen_random_uuid(),
    mosque_id uuid references public.mosques,
    source_id text unique,
    details jsonb not null,
    status text not null default 'pending' check (status in ('pending', 'approved', 'rejected')),
    created_at timestamptz not null default now()
);

create table public.booking_days (
    mosque_id uuid not null references public.mosques,
    booking_date date not null,
    capacity integer not null check (capacity > 0),
    primary key (mosque_id, booking_date)
);

create table public.bookings (
    id uuid primary key default gen_random_uuid(),
    mosque_id uuid not null,
    booking_date date not null,
    quantity integer not null check (quantity > 0),
    status text not null check (status in ('held', 'confirmed', 'released')),
    donor jsonb not null,
    amount_cents integer check (amount_cents > 0),
    stripe_session_id text unique,
    proof_object text,
    source_id text unique,
    created_at timestamptz not null default now(),
    foreign key (mosque_id, booking_date) references public.booking_days
);
create index bookings_capacity_idx on public.bookings (mosque_id, booking_date, status);

alter table public.mosques enable row level security;
alter table public.mosque_admins enable row level security;
alter table public.mosque_applications enable row level security;
alter table public.booking_days enable row level security;
alter table public.bookings enable row level security;

revoke all on public.mosques, public.mosque_admins, public.mosque_applications,
    public.booking_days, public.bookings from public, anon, authenticated;
grant select on public.mosques, public.mosque_admins, public.booking_days,
    public.bookings to authenticated;
grant select, insert, update, delete on public.mosques, public.mosque_admins,
    public.mosque_applications, public.booking_days, public.bookings to service_role;

create policy own_memberships on public.mosque_admins for select to authenticated
    using (user_id = (select auth.uid()));
create policy own_mosque on public.mosques for select to authenticated
    using (id in (select mosque_id from public.mosque_admins));
create policy own_days on public.booking_days for select to authenticated
    using (mosque_id in (select mosque_id from public.mosque_admins));
create policy own_bookings on public.bookings for select to authenticated
    using (mosque_id in (select mosque_id from public.mosque_admins));

create function public.reserve_iftar(
    p_mosque_id uuid, p_date date, p_quantity integer, p_donor jsonb,
    p_amount_cents integer default null
) returns uuid
language plpgsql set search_path = ''
as $$
declare
    day_capacity integer;
    occupied bigint;
    booking_id uuid;
begin
    if p_quantity is null or p_quantity <= 0 then
        raise exception 'Booking quantity must be positive' using errcode = '22023';
    end if;

    -- Keep competing reservations for the same mosque and date in order.
    select d.capacity into day_capacity
    from public.booking_days d join public.mosques m on m.id = d.mosque_id
    where d.mosque_id = p_mosque_id and d.booking_date = p_date and m.active
    for update of d;
    if not found then
        raise exception 'Booking date is unavailable' using errcode = '22023';
    end if;

    select coalesce(sum(quantity), 0) into occupied from public.bookings
    where mosque_id = p_mosque_id and booking_date = p_date
      and status in ('held', 'confirmed');
    if p_quantity > day_capacity - occupied then
        raise exception 'Not enough slots available' using errcode = 'P0001';
    end if;

    insert into public.bookings (mosque_id, booking_date, quantity, status, donor, amount_cents)
    values (p_mosque_id, p_date, p_quantity,
            case when p_amount_cents is null then 'confirmed' else 'held' end,
            p_donor, p_amount_cents)
    returning id into booking_id;
    return booking_id;
end;
$$;

-- The server verifies Stripe's event and supplies the checkout details.
create function public.settle_iftar(
    p_booking_id uuid, p_session_id text, p_amount_cents integer
) returns void
language plpgsql set search_path = ''
as $$
declare
    booking public.bookings%rowtype;
begin
    select * into booking from public.bookings where id = p_booking_id for update;
    if not found
        or nullif(p_session_id, '') is null
        or booking.amount_cents is null
        or booking.amount_cents is distinct from p_amount_cents
        or (booking.stripe_session_id is not null and booking.stripe_session_id <> p_session_id)
        or booking.status = 'released' then
        raise exception 'Checkout does not match a payable booking' using errcode = '22023';
    end if;

    update public.bookings set status = 'confirmed', stripe_session_id = p_session_id
    where id = p_booking_id and status = 'held';
end;
$$;

revoke execute on function public.reserve_iftar(uuid, date, integer, jsonb, integer),
    public.settle_iftar(uuid, text, integer) from public, anon, authenticated;
grant execute on function public.reserve_iftar(uuid, date, integer, jsonb, integer),
    public.settle_iftar(uuid, text, integer) to service_role;

-- The server calls this after creating a Stripe session. A webhook may win the race.
create function public.attach_iftar_checkout(p_booking_id uuid, p_session_id text)
returns void
language plpgsql set search_path = ''
as $$
begin
    update public.bookings set stripe_session_id = p_session_id
    where id = p_booking_id and amount_cents is not null
      and nullif(p_session_id, '') is not null
      and status in ('held', 'confirmed')
      and (stripe_session_id is null or stripe_session_id = p_session_id);
    if not found then
        raise exception 'Checkout does not match the reservation' using errcode = '22023';
    end if;
end;
$$;

-- Release only after Stripe confirms expiration or session creation definitively fails.
create function public.release_iftar(p_booking_id uuid, p_session_id text default null)
returns boolean
language plpgsql set search_path = ''
as $$
begin
    update public.bookings set status = 'released',
           stripe_session_id = coalesce(stripe_session_id, p_session_id)
    where id = p_booking_id and status = 'held'
      and (stripe_session_id is null or stripe_session_id = p_session_id);
    return found;
end;
$$;

revoke execute on function public.attach_iftar_checkout(uuid, text),
    public.release_iftar(uuid, text) from public, anon, authenticated;
grant execute on function public.attach_iftar_checkout(uuid, text),
    public.release_iftar(uuid, text) to service_role;

insert into storage.buckets (id, name, public)
values ('iftar-private-uploads', 'iftar-private-uploads', false);
