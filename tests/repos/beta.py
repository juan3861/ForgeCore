def helper(x):
    return x + 100


def beta_pipeline(values):
    return [helper(v) for v in values]
