"""Shared screening templates. Only the current candidate supplies answers."""

import re

# Keys are stable storage identifiers. Do not copy employer text into shared
# settings or infer consent, sponsorship, relocation or unrelated locations.
CITY_NAMES = {
    "bengaluru": ("Bengaluru", "Bangalore"),
    "hyderabad": ("Hyderabad",),
    "pune": ("Pune",),
    "mumbai": ("Mumbai",),
    "chennai": ("Chennai",),
    "noida": ("Noida",),
    "gurugram": ("Gurugram", "Gurgaon"),
    "delhi": ("New Delhi", "Delhi"),
    "ahmedabad": ("Ahmedabad",),
    "kolkata": ("Kolkata",),
}
QUESTIONS = {
    "high_ownership": "Do you thrive in roles with high ownership and independence?",
    "india_travel": "Are you able and willing to travel across India for work?",
    "india_authorized": "Are you legally authorized to work in India?",
    "india_sponsorship": "Do you need visa sponsorship now or in the future in India?",
    **{
        f"{city}_{mode}": f"Can you work {description} in {names[0]}?"
        for city, names in CITY_NAMES.items()
        for mode, description in (
            ("onsite", "onsite five days a week"),
            ("hybrid", "on a hybrid schedule"),
        )
    },
}
ALIASES = {
    "current salary": "current_salary",
    "what is current salary": "current_salary",
    "what is your current salary": "current_salary",
    "current annual salary": "current_salary",
    "current ctc": "current_salary",
    "what is your current ctc": "current_salary",
    "what is you current ctc": "current_salary",
    "expected salary": "expected_salary",
    "expected annual salary": "expected_salary",
    "expected ctc": "expected_salary",
    "salary expectation": "expected_salary",
    "what is your salary expectation": "expected_salary",
    "what is your expected ctc": "expected_salary",
    "whats your ctc expectation": "expected_salary",
    "please disclose your annual salary expectations": "expected_salary",
    "notice period": "notice_period",
    "what is your notice period": "notice_period",
    "what is your notice period earliest joining date": "notice_period",
    "what is your current notice period and earliest joining date in days": "notice_period",
    "what is your official notice period": "notice_period",
    "if selected for the role by when can you start": "notice_period",
    "this role requires you to have high agency ownership are you someone who thrives under high agency ownership": "high_ownership",
    "are you comfortable with high ownership": "high_ownership",
    "do you thrive in a high ownership environment": "high_ownership",
    "this role requires you to be able and willing to travel across all of india are you able to meet this requirement": "india_travel",
    "are you willing and able to travel across india": "india_travel",
    "are you legally authorized to work in india": "india_authorized",
    "will you now or in the future require visa sponsorship in india": "india_sponsorship",
}


def valid_city(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"[\w .’'-]{1,80}(?:, [\w .’'-]{1,80}){1,2}", value)
    )


def normalize(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


_CITY_LOOKUP = {
    name.casefold() + suffix: city
    for city, names in CITY_NAMES.items()
    for name in names
    for suffix in ("", " india", " ind")
}
_CITY_LOOKUP.update(
    {
        "bengaluru karnataka india": "bengaluru",
        "bangalore karnataka india": "bengaluru",
        "pune maharashtra india": "pune",
        "mumbai maharashtra india": "mumbai",
        "hyderabad telangana india": "hyderabad",
        "gurugram haryana india": "gurugram",
        "noida uttar pradesh india": "noida",
        "chennai tamil nadu india": "chennai",
        "kolkata west bengal india": "kolkata",
        "ahmedabad gujarat india": "ahmedabad",
        "new delhi delhi india": "delhi",
    }
)


def screening_key(label, location=""):
    question = normalize(label)
    key = ALIASES.get(question)
    if key:
        return key
    if not any(word in question for word in ("monthly", "month", "hourly", "hour", "per week", "expected")):
        if re.fullmatch(
            r"(?:could you (?:please )?share )?(?:what is )?(?:your )?current (?:fixed )?(?:salary|ctc|compensation)(?: fixed)?",
            question,
        ):
            return "current_salary"
    if not any(word in question for word in ("monthly", "month", "hourly", "hour", "per week", "current")):
        if re.fullmatch(
            r"(?:could you (?:please )?share |please share )?(?:what (?:is|are) )?(?:your )?(?:expected (?:salary|ctc|compensation)|compensation expectations?(?: for this position)?)",
            question,
        ):
            return "expected_salary"
    if re.match(
        r"^are you (?:currently )?legally (?:authorized|permitted|entitled) to work in india\b",
        question,
    ) and "sponsor" not in question:
        return "india_authorized"
    # Accept only a single, unambiguous Indian posting location.
    place = normalize(location or "")
    city = _CITY_LOOKUP.get(place)
    if city or place == "india":
        if question in {
            "are you legally permitted to work in the country where the job is located",
            "are you legally authorized to work in the country where this position is located",
            "are you legally authorized to work in the location of this job",
            "are you legally authorized to work in the country you are applying to",
            "are you authorized to work in the country specified for this role",
        }:
            return "india_authorized"
        if question in {
            "will you now or in the future require visa sponsorship",
            "do you now or will you in future require sponsorship for continued work authorization",
        }:
            return "india_sponsorship"
        if not city:
            return None
        if (
            question
            == "are you okay with working from the office location stated in this job posting 5 days a week"
        ):
            return f"{city}_onsite"
        if (
            city == "bengaluru"
            and question
            == "are you comfortable working from office 5 days a week location koramangala bengaluru"
        ):
            return "bengaluru_onsite"
        for alias in CITY_NAMES[city]:
            office = alias.casefold()
            if (
                question
                == f"would you be comfortable working from our {office} office on a hybrid basis"
            ):
                return f"{city}_hybrid"
            if re.search(rf"\b(?:hybrid|2 days|two days|3 days|three days)\b", question) and office in question:
                return f"{city}_hybrid"
            if (
                re.search(rf"\bwork(?:ing)? (?:from (?:our|the) |on ?site in ){office}\b", question)
                or re.search(rf"\bwork(?:ing)? (?:full[- ]?time )?(?:in[- ]?office )?from (?:our|the) {office} office\b", question)
                or re.search(rf"\bwork from office\b.*\b{office}\b", question)
            ) and (
                re.search(r"\b(?:comfortable|willing|fine|okay|ok|open)\b", question)
                or question.startswith("work from office")
            ):
                return f"{city}_hybrid" if "hybrid" in question else f"{city}_onsite"
            if re.fullmatch(
                r"are you (?:comfortable|okay|ok|willing) (?:with |to )?working? (?:from (?:the )?office|on ?site)"
                rf"(?: in {office})? (?:5|five) days (?:a|per) week(?: in {office})?",
                question,
            ):
                return f"{city}_onsite"
    return None
