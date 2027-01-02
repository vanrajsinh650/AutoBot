"""Review-time suggestions and a second, worker-side check before any data entry."""

import itertools
import json
import re

from src.application.autofill_policy import verified_contact_answer
from src.application.screening import screening_key, valid_city


def contact(job):
    candidate = {
        **job,
        **{k: job.get(k + "_url") for k in ("linkedin", "github", "portfolio")},
    }
    names = (job.get("full_name") or "").split()
    if len(names) == 2:
        candidate.update(first_name=names[0], last_name=names[1])
    return candidate


def digits(value):
    if not re.fullmatch(r"\+?[0-9][0-9 ().-]*", value or ""):
        return ""
    return re.sub(r"\D", "", value)


def phone_pair(fields, phone):
    """Only split an explicit international number next to its exact dial selector."""
    if not phone or not phone.startswith("+") or not digits(phone):
        return None
    for i, (country, number) in enumerate(itertools.pairwise(fields)):
        if (country.get("name"), number.get("name"), number["type"]) != (
            "country",
            "phone",
            "tel",
        ):
            continue
        if country["label"].strip(" *:").casefold() != "country":
            continue
        matches = []
        for option in country.get("options", []):
            code = re.search(r" \+([0-9]{1,4})$", option)
            if code and digits(phone).startswith(code[1]):
                matches.append((option, digits(phone)[len(code[1]) :]))
        if len(matches) == 1 and matches[0][1]:
            return i, *matches[0]
    return None


def address_parts(fields, saved):
    """Match a single residential address block, never a preferred city."""
    city = saved.get("current_city", "")
    if not valid_city(city) or city.count(",") != 2:
        return {}
    labels = [f["label"].strip(" *:").casefold() for f in fields]
    if labels.count("address line 1") != 1:
        return {}
    start = labels.index("address line 1")
    block = labels[start : start + 6]
    if sorted(block) != [
        "address line 1",
        "address line 2",
        "city",
        "country",
        "postal code",
        "state",
    ]:
        return {}
    return {
        start + block.index(name): value
        for name, value in zip(
            ("city", "state", "country"), city.split(", "), strict=True
        )
    }


def preflight(job, fields, answers):
    if len(fields) != len(answers):
        raise ValueError("Review every answer before sending.")
    candidate = contact(job)
    saved = json.loads(job.get("screening_answers") or "{}")
    address = address_parts(fields, saved)
    pair = phone_pair(fields, candidate.get("phone"))
    if pair:
        i, option, number = pair
        if answers[i + 1] and (
            answers[i] != option
            or digits(answers[i + 1]) != number
            or answers[i + 1].startswith("+")
        ):
            raise ValueError(
                "Check the phone country and national number against your profile."
            )
    for index, (f, value) in enumerate(zip(fields, answers, strict=True)):
        kind = f["type"]
        label = f["label"]
        error = f"Field {index + 1} ({kind})"
        if (
            not isinstance(value, str)
            or len(value) > 4000
            or (f["required"] and not value.strip())
        ):
            raise ValueError(error + " requires a valid answer.")
        if (
            kind == "checkbox"
            and f["required"]
            and not f.get("ashby_yesno")
            and value != "Yes"
        ) or (
            value and f.get("options") and value not in f["options"]
        ):
            raise ValueError(error + " requires an exact reviewed option.")
        if (
            kind == "file"
            and value != job["version_name"]
            or kind == "omit-file"
            and value
        ):
            raise ValueError(error + " has the wrong attachment.")
        if not value:
            continue
        if index in address and value.strip().casefold() != address[index].casefold():
            raise ValueError(error + " differs from your current address.")
        if kind == "city" and not valid_city(value):
            raise ValueError(error + " requires a complete city and country.")
        expected = verified_contact_answer(label, candidate, field_type=kind)
        if pair and index == pair[0] + 1:
            expected = None  # already compared together with the prefix
        if expected and value != expected:
            raise ValueError(error + " differs from your verified contact details.")
        key = screening_key(label, job.get("location", ""))
        if kind == "city":
            key = "current_city"
        if key in {
            "current_city",
            "current_salary",
            "expected_salary",
            "india_authorized",
            "india_sponsorship",
        } and saved.get(key):
            if key in {"current_salary", "expected_salary"} and f.get("options"):
                from src.application.reviewed import suggest_screening_answers

                draft = dict(f, value="")
                suggest_screening_answers([draft], saved, job.get("location", ""))
                correct = draft["value"]
            else:
                correct = saved[key]
            if value.casefold().strip() != correct.casefold().strip():
                raise ValueError(
                    error
                    + " conflicts with your saved answer. Check units and update Settings if needed."
                )
        if kind in {"text", "email", "tel", "url", "textarea"} and f.get("constraints"):
            lower, upper = f["constraints"][3:5]
            size = len(value.encode("utf-16-le")) // 2
            if (lower and size < int(lower)) or (upper and size > int(upper)):
                raise ValueError(error + " is outside the permitted length.")
