"""F24: fast and cheap, measured. A fixed workload of recorded missions, run with each speed technique alone and
combined, on the Claude plan brain. See docs/contracts/F24.md.

    python -m tanishi.speed run --workload DIR --techniques caching,parallel --seed 0 --concurrency 1 \\
        --brain plan --label test --out DIR
"""
