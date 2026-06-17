"""Domain layer: enterprise business rules (pure).

Entities, the signal strategies, risk sizing/governor, the execution simulator,
telemetry row builders, and the ports (abstractions) the outer layers implement.
Imports only ``breakq.shared`` + pandas/numpy/stdlib — never infrastructure,
application, or interface.
"""
