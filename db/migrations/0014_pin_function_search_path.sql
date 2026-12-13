-- 0014_pin_function_search_path.sql
-- Pin search_path on the remaining SECURITY INVOKER functions so a caller's
-- search_path can never redirect the objects they reference
-- (Supabase advisor lint 0011_function_search_path_mutable).
alter function public.tg_set_updated_at() set search_path = public;
alter function public.tg_block_mutation() set search_path = public;
alter function public.current_principal_id() set search_path = public;
alter function public.tg_budget_non_negative() set search_path = public;
alter function public.assert(boolean, text, text) set search_path = public;
alter function public.tg_expense_experiment_cap() set search_path = public;
