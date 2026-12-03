alter table public.booking_days add column bookable boolean not null default true;

create function public.set_mosque_booking_state(p_mosque_id uuid, p_active boolean)
returns boolean
language plpgsql set search_path = ''
as $$
declare
    mosque public.mosques%rowtype;
    first_day date;
    last_day date;
    daily_capacity integer;
begin
    select * into mosque from public.mosques where id = p_mosque_id for update;
    if not found or not (mosque.settings ? 'capacity') or p_active is null then
        return false;
    end if;
    if mosque.active = p_active then
        return true;
    end if;

    if p_active then
        first_day := (mosque.settings->>'start')::date;
        last_day := (mosque.settings->>'end')::date;
        daily_capacity := (mosque.settings->>'capacity')::integer;
        if first_day is null or last_day is null or last_day - first_day not between 0 and 366
            or daily_capacity is null or daily_capacity not between 1 and 500 then
            raise exception 'Save a valid schedule before opening bookings' using errcode = '22023';
        end if;
        update public.booking_days set bookable = false where mosque_id = p_mosque_id;
        insert into public.booking_days (mosque_id, booking_date, capacity, bookable)
        select p_mosque_id, first_day + offsets.day, daily_capacity, true
        from generate_series(0, last_day - first_day) as offsets(day)
        where (mosque.settings->'days') @> jsonb_build_array(extract(isodow from first_day + offsets.day)::integer - 1)
        on conflict (mosque_id, booking_date) do update
        set capacity = excluded.capacity, bookable = true;
        if not found then
            raise exception 'The schedule has no booking dates' using errcode = '22023';
        end if;
        if exists (
            select from public.booking_days d join public.bookings b
              on (b.mosque_id, b.booking_date) = (d.mosque_id, d.booking_date)
            where d.mosque_id = p_mosque_id and d.bookable and b.status in ('held', 'confirmed')
            group by d.booking_date, d.capacity having sum(b.quantity) > d.capacity
        ) then
            raise exception 'Daily capacity is below existing reservations' using errcode = '22023';
        end if;
    end if;

    update public.mosques set active = p_active where id = p_mosque_id;
    return true;
end;
$$;

revoke execute on function public.set_mosque_booking_state(uuid, boolean) from public, anon, authenticated;
grant execute on function public.set_mosque_booking_state(uuid, boolean) to service_role;

create or replace function public.reserve_iftar(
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

    -- Share the mosque lock with other bookings and serialize against switching it off.
    perform 1 from public.mosques where id = p_mosque_id and active for share;
    if not found then
        raise exception 'Booking date is unavailable' using errcode = '22023';
    end if;

    -- Keep competing reservations for the same mosque and date in order.
    select d.capacity into day_capacity
    from public.booking_days d
    where d.mosque_id = p_mosque_id and d.booking_date = p_date and d.bookable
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
