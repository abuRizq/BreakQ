"""The validation statistics library (scipy/statsmodels-backed, pure functions).

Sharpe inference (PSR / DSR / minTRL with HAC-adjusted standard errors),
stationary & circular block bootstraps, multiple-testing corrections (expected
max Sharpe, White's Reality Check, Hansen's SPA, Romano-Wolf StepM, BH-FDR),
CSCV probability of backtest overfitting, permutation-test machinery, paired
fold inference and causal regime labelling.  No engine imports — everything in
here operates on plain numpy arrays / pandas objects.
"""
