def helper(x):
    return x * 2


def alpha_pipeline(values):
    return [helper(v) for v in values]
