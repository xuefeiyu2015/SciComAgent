-- Invited users become members — also when the invite is recorded after insert.
--
-- Supabase creates an invited user with one INSERT and sets auth.users.invited_at
-- in a later UPDATE, so handle_new_user (which runs on INSERT) sees no invite and
-- files the user as 'pending'. This trigger promotes a pending user to 'member'
-- the moment invited_at is set. Admins and demo guests are never touched.

create or replace function public.handle_user_invited()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  update public.profiles
     set role = 'member'
   where id = new.id
     and role = 'pending';
  return new;
end;
$$;

drop trigger if exists on_auth_user_invited on auth.users;
create trigger on_auth_user_invited
  after update of invited_at on auth.users
  for each row
  when (old.invited_at is null and new.invited_at is not null)
  execute function public.handle_user_invited();

-- Users invited before this migration ran.
update public.profiles p
   set role = 'member'
  from auth.users u
 where u.id = p.id
   and u.invited_at is not null
   and p.role = 'pending';
