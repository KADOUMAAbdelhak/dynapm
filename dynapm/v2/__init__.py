"""DynAPM v2: skill-gated, drift-aware predictive profile maintenance.

All components follow `causal-timeline-v3`: anything decided at time t uses only
data at or before t, and a forecast's skill is scored only after its whole truth
horizon (t, t+24h] has elapsed.
"""
