alter function public.set_mosque_booking_state(uuid, boolean)
    rename to set_configured_mosque_booking_state;

create function public.set_mosque_booking_state(p_mosque_id uuid, p_active boolean)
returns boolean
language plpgsql set search_path = ''
as $$
declare
    mosque public.mosques%rowtype;
begin
    select * into mosque from public.mosques where id = p_mosque_id for update;
    if not found or p_active is null then
        return false;
    end if;
    if mosque.active = p_active then
        return true;
    end if;
    if mosque.settings ? 'capacity' then
        return public.set_configured_mosque_booking_state(p_mosque_id, p_active);
    end if;
    if p_active and not exists (
        select from public.booking_days where mosque_id = p_mosque_id and bookable
    ) then
        raise exception 'Save a valid schedule before opening bookings' using errcode = '22023';
    end if;
    -- Earlier mosques already have their booking dates in booking_days.
    update public.mosques set active = p_active where id = p_mosque_id;
    return true;
end;
$$;

revoke execute on function public.set_mosque_booking_state(uuid, boolean) from public, anon, authenticated;
grant execute on function public.set_mosque_booking_state(uuid, boolean) to service_role;
