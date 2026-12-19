-- Speed up first-login student lookup by roll number
do $$
begin
  if to_regclass('public.student_details') is not null
     and exists (select 1 from information_schema.columns where table_schema='public' and table_name='student_details' and column_name='Roll No.') then
    execute 'create index if not exists idx_student_details_roll_no on public.student_details ("Roll No.")';
  end if;
end;
$$;

