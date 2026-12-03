"""The model that runs in production. The research ladder (research/evaluate.py) builds up to it.

One spec serves every cohort: business jets are fitted jointly with the ADS-B Exchange record
(`final_joint`), the other cohorts on their adsb.fi counts alone (`final_single`).
"""
from dataclasses import fields

from model import Spec
from joint import Joint

HOL = ["roles", "special", "offsets_shape", "xmas_dow"]
HOL_J = HOL + ["jewish"]  # + Rosh Hashanah, Yom Kippur and Passover on workdays
FINAL = dict(trend="hinge", lam_hinge=500, half_life=365, season=5, holiday=HOL, off_window=5, lam_hol=10,
             hol_sens=True, season_shape=6, season_shape_annual=2, season_dow=3, season_dow_shape=3, dst_block=True)

# Final model: the same spec fitted jointly with the ADS-B Exchange airborne record (2020-2026),
# minimizing absolute error in aircraft.
FINAL_J = dict(x_half_life=1095, x_season=False, loss="abs", lam_hol=3, x_weight=2, holiday=HOL_J,
               # finer calendar: each weekday's own yearly cycle (8 harmonics), the first week of the month,
               # and the weeks around Easter
               season_dow=8, season_dow_shape_annual=3, dom="start", easter_weeks=(-4, 2))
JOINT_FIELDS = {f.name for f in fields(Joint)} - {"base"}


def final_joint(name="final", **kw):
    """Final joint model with overrides; keys are Joint fields or Spec fields."""
    kw = {**FINAL_J, **kw}
    jk = {k: v for k, v in kw.items() if k in JOINT_FIELDS}
    sk = {k: v for k, v in kw.items() if k not in JOINT_FIELDS}
    return Joint(Spec(name, **{**FINAL, **sk}), **jk)


def final_single(name="final", **kw):
    """The same model without a second record."""
    kw = {**FINAL_J, **kw}
    return Spec(name, **{**FINAL, **{k: v for k, v in kw.items() if k not in JOINT_FIELDS}})
