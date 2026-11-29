int helper_fn(void);

int outer_fn(void)
{
    return helper_fn();
}
