"""The live Daily Retro data_schema contract, including null metadata and bool alias."""
DAILY_RETRO = {"fields": [
    dict(id=key, max=maximum, min=minimum, name=name, type=kind, unit=unit, default=default,
         options=None, required=False, help_text=help_text)
    for key, name, kind, minimum, maximum, unit, default, help_text in (
        ("went_well", "Went well", "text", None, None, None, None, None),
        ("went_poorly", "Went poorly", "text", None, None, None, None, None),
        ("energy", "Energy", "rating", 1.0, 10.0, None, None, None),
        ("focus", "Focus", "rating", 1.0, 10.0, None, None, None),
        ("mood", "Mood", "rating", 1.0, 10.0, None, None, None),
        ("vyvanse_dose_mg", "Vyvanse dose mg", "number", 0.0, None, "mg", 50, "Starts at 50 mg; edit for this check-in."),
        ("vyvanse_percent_taken", "Vyvanse % taken", "rating", 0.0, 100.0, "%", None, None),
        ("vyvanse_time", "Vyvanse time", "text", None, None, None, None, None),
        ("real_food_with_dose", "Real food with Vyvanse", "bool", None, None, None, None, None),
        ("notes", "Notes / deliverable shipped", "text", None, None, None, None, None))]}
DAILY_VALUES = dict(went_well="Shipped the feature", went_poorly=None, energy=8, focus=7, mood=9,
                    vyvanse_dose_mg=50, vyvanse_percent_taken=100, vyvanse_time="08:30",
                    real_food_with_dose=False, notes="Verified delivery")
