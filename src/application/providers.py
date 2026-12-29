"""Pure provider rules. Adapters have no network, storage or consent authority."""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class Adapter:
    name: str
    confirmation: str = ""
    suffix: str = ""

    def identify(self, job):
        u = urlsplit(job["apply_url"])
        parts = [p for p in u.path.strip("/").split("/") if p]
        if self.name == "greenhouse" and u.path == "/embed/job_app":
            q = parse_qs(u.query)
            tenant, posting = q["for"][0], q["token"][0]
        elif self.name in (
            "lever",
            "ashby",
            "greenhouse",
            "smartrecruiters",
            "workable",
        ):
            tenant = parts[0]
            posting = parts[2] if self.name in ("greenhouse", "workable") else parts[1]
            if self.name == "smartrecruiters":
                posting = posting.split("-")[0]
        elif self.name == "workday":
            tenant = (u.hostname or "").split(".")[0]
            posting = parts[-1] if parts else ""
        elif self.name == "generic":
            tenant = u.hostname or ""
            posting = parts[-1] if parts else ""
        else:
            tenant = (u.hostname or "").split(".")[0]
            posting = parts[1] if self.name in ("jazzhr", "recruitee") else parts[-1]
            if self.name in ("teamtailor", "breezy"):
                posting = posting.split("-", 1)[0]
        return (
            not job.get("ats_tenant") or tenant.casefold() == job["ats_tenant"].casefold()
        ) and (not job.get("ats_job_id") or str(job["ats_job_id"]) == posting)

    def inspect_url(self, url):
        if self.suffix and not url.rstrip("/").endswith(self.suffix):
            return url.rstrip("/") + self.suffix
        return url

    def normalize(self, label):
        return " ".join(label.split())

    def validate(self, job):
        if self.name == "generic":
            u = urlsplit(job["apply_url"])
            if u.scheme != "https" or not u.netloc:
                raise ValueError("Generic form URL must use HTTPS.")
            return
        if not self.identify(job):
            raise ValueError("Destination tenant or posting mismatch.")

    def fill(self, field):
        return field["type"] in (
            "text",
            "email",
            "url",
            "tel",
            "textarea",
            "select-one",
            "radio",
            "checkbox",
            "combobox",
            "city",
            "search_single",
            "file",
            "omit-file",
            "number",
            "date",
        )

    def before_send(self):
        if not self.confirmation:
            raise ValueError("Provider has no verified confirmation policy.")

    def parse_receipt(self, line):
        return bool(
            self.confirmation
            and re.fullmatch(self.confirmation, line.strip(), re.IGNORECASE)
        )


ADAPTERS = {
    a.name: a
    for a in (
        Adapter(
            "greenhouse",
            r"thank you for applying!?|your application has been received[.!]?",
        ),
        Adapter("lever", r"application submitted!?|thanks for applying!?", "/apply"),
        Adapter(
            "ashby", r"application submitted!?|thank you for applying!?", "/application"
        ),
        Adapter(
            "smartrecruiters",
            r"thank you for your application!?|your application has been sent[.!]?",
        ),
        Adapter(
            "personio",
            r"thank you for your application!?|your application has been submitted[.!]?",
        ),
        *(
            Adapter(n)
            for n in (
                "workable",
                "teamtailor",
                "breezy",
                "bamboohr",
                "jazzhr",
                "recruitee",
                "workday",
                "generic",
            )
        ),
    )
}
