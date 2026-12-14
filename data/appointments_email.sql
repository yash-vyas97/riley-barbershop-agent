-- Week 3: customers can ask for an email confirmation, so bookings can store an email.
alter table appointments add column if not exists email text;
