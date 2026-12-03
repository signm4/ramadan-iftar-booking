alter table public.mosque_applications
    add column decline_reason text,
    add column decline_email_status text
        check (decline_email_status in ('pending', 'sending', 'sent'));

create function public.decide_mosque_application(p_application_id uuid, p_decision text, p_reason text)
returns boolean
language plpgsql set search_path = ''
as $$
declare
    application public.mosque_applications%rowtype;
    new_mosque_id uuid;
begin
    if p_decision is null or p_decision not in ('approve', 'reject') then
        raise exception 'Invalid application decision' using errcode = '22023';
    end if;

    if p_decision = 'reject' and (p_reason is null or length(btrim(p_reason)) not between 1 and 2000) then
        raise exception 'A decline reason is required' using errcode = '22023';
    end if;

    select * into application from public.mosque_applications
    where id = p_application_id for update;
    if not found or application.status <> 'pending' then
        return false;
    end if;

    if p_decision = 'approve' then
        insert into public.mosques (slug, name, active, settings)
        values ('mosque-' || application.id, application.details->>'name', false,
                (application.details - 'pictures') || '{"payment_verified":false}')
        returning id into new_mosque_id;
    end if;

    update public.mosque_applications
    set status = case p_decision when 'approve' then 'approved' else 'rejected' end,
        mosque_id = new_mosque_id,
        decline_reason = case when p_decision = 'reject' then btrim(p_reason) end,
        decline_email_status = case when p_decision = 'reject' then 'pending' end
    where id = application.id;
    return true;
end;
$$;

revoke execute on function public.decide_mosque_application(uuid, text) from public, anon, authenticated;
grant execute on function public.decide_mosque_application(uuid, text) to service_role;
