
create table public.users (
    telegram_id bigint primary key,
    username text,
    captcha_answer text,
    captcha_passed boolean default false,
    pending_referrer bigint,
    referral_count integer default 0,
    created_at timestamptz default now()
);

create table public.referrals (
    id bigint generated always as identity primary key,
    referrer_id bigint not null references public.users(telegram_id),
    referred_id bigint unique not null references public.users(telegram_id),
    created_at timestamptz default now()
);

alter table public.users enable row level security;
alter table public.referrals enable row level security;

create or replace function public.add_referral(
    p_referrer bigint,
    p_referred bigint
)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
    inserted_count integer;
begin
    if p_referrer = p_referred then
        return false;
    end if;

    if not exists (
        select 1 from public.users
        where telegram_id = p_referrer
    ) then
        return false;
    end if;

    insert into public.referrals(referrer_id, referred_id)
    values (p_referrer, p_referred)
    on conflict (referred_id) do nothing;

    get diagnostics inserted_count = row_count;

    if inserted_count = 1 then
        update public.users
        set referral_count = referral_count + 1
        where telegram_id = p_referrer;

        return true;
    end if;

    return false;
end;
$$;

revoke all on function public.add_referral(bigint,bigint)
from public, anon, authenticated;

grant execute on function public.add_referral(bigint,bigint)
to service_role;
