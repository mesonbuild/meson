int outer_fn(void);

int main(void)
{
    return outer_fn() ? 0 : 1;
}
