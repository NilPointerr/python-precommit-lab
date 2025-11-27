def categorize_age(age):
    """Grade B – slightly complex but acceptable"""
    if age < 13:
        return "Child"
    elif age < 18:
        return "Teen"
    elif age < 30:
        return "Young Adult"
    elif age < 60:
        return "Adult"
    else:
        return "Senior"
