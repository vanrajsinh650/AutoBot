"""Pure provider rules and explicit ATS execution capability matrix."""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class Adapter:
    name: str
    confirmation: str = ""
    suffix: str = ""
    exact_form_verified: bool = False
    form_inspection_supported: bool = False
    form_filling_supported: bool = False
    submission_supported: bool = False
    employer_receipt_verified: bool = False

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
            tenant = parts[0] if parts else ""
            if self.name in ("greenhouse", "workable"):
                posting = parts[2] if len(parts) >= 3 else (parts[-1] if parts else "")
            elif self.name == "smartrecruiters" and parts and parts[0] == "oneclick-ui":
                tenant = parts[2] if len(parts) >= 3 else ""
                posting = parts[4] if len(parts) >= 5 else ""
                job_id = str(job.get("ats_job_id") or "")
                tenant_ok = not job.get("ats_tenant") or tenant.casefold() == job["ats_tenant"].casefold()
                return tenant_ok and (not job_id or len(posting) >= 8)
            else:
                posting = parts[1] if len(parts) >= 2 else ""
            if self.name == "smartrecruiters" and posting:
                posting = posting.split("-")[0]
        elif self.name == "pinpoint":
            tenant = (u.hostname or "").split(".")[0]
            posting = parts[2] if len(parts) >= 3 and parts[1] == "postings" else (parts[-1] if parts else "")
            if not (u.hostname or "").lower().endswith(".pinpointhq.com") or "postings" not in parts:
                return False
            job_id = str(job.get("ats_job_id") or "")
            tenant_ok = not job.get("ats_tenant") or tenant.casefold() == job["ats_tenant"].casefold()
            # Canonical Pinpoint discovery stores numeric posting id while URL uses UUID slug.
            posting_ok = not job_id or job_id == posting or (job_id.isdigit() and len(posting) >= 8)
            return tenant_ok and posting_ok
        elif self.name == "workday":
            tenant = (u.hostname or "").split(".")[0]
            posting = parts[-1] if parts else ""
        elif self.name in ("generic", "custom_website", "custom_site"):
            tenant = u.hostname or ""
            posting = parts[-1] if parts else ""
            return u.scheme == "https" and bool(u.netloc)
        else:
            tenant = (u.hostname or "").split(".")[0]
            posting = parts[1] if self.name in ("jazzhr", "recruitee") and len(parts) >= 2 else (parts[-1] if parts else "")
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
        if not self.confirmation or not self.submission_supported:
            raise ValueError("Provider has no verified confirmation policy.")

    def parse_receipt(self, line):
        return bool(
            self.confirmation
            and self.employer_receipt_verified
            and re.fullmatch(self.confirmation, line.strip(), re.IGNORECASE)
        )


ADAPTERS = {
    a.name: a
    for a in (
        Adapter(
            "greenhouse",
            r"thank you for applying!?|your application has been received[.!]?",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        Adapter(
            "lever",
            r"application submitted!?|thanks for applying!?",
            "/apply",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        Adapter(
            "ashby",
            r"application submitted!?|thank you for applying!?",
            "/application",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        Adapter(
            "smartrecruiters",
            r"thank you for your application!?|your application has been sent[.!]?",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        Adapter(
            "personio",
            r"thank you for your application!?|your application has been submitted[.!]?",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        Adapter(
            "pinpoint",
            r"thank you for applying!?|your application (?:has been )?(?:received|submitted)[.!]?|application (?:successfully )?submitted[.!]?",
            "/applications/new",
            exact_form_verified=True,
            form_inspection_supported=True,
            form_filling_supported=True,
            submission_supported=True,
            employer_receipt_verified=True,
        ),
        *(
            Adapter(n, form_inspection_supported=True, form_filling_supported=True)
            for n in (
                "workable",
                "teamtailor",
                "breezy",
                "bamboohr",
                "jazzhr",
                "recruitee",
                "freshteam",
                "zoho_recruit",
                "custom_website",
                "custom_site",
                "generic",
            )
        ),
        *(
            Adapter(n)
            for n in (
                "workday",
                "rippling",
                "oracle_recruiting",
                "sap_successfactors",
                "taleo",
                "adp_recruiting",
                "ukg",
                "dayforce",
            )
        ),
    )
}


def capability_matrix() -> list[dict[str, object]]:
    """Classify every discovered ATS integration strictly by verified execution tier."""
    rows: list[dict[str, object]] = []
    for name, adapter in ADAPTERS.items():
        if name == "generic":
            continue
        if adapter.submission_supported and adapter.employer_receipt_verified:
            tier = "full_verified"
        elif adapter.form_filling_supported and adapter.form_inspection_supported:
            tier = "autofill_and_inspect"
        elif adapter.form_inspection_supported:
            tier = "form_inspection"
        else:
            tier = "discovery_only"
        rows.append(
            {
                "provider": name,
                "discovery_supported": True,
                "form_inspection_supported": adapter.form_inspection_supported,
                "exact_form_verified": adapter.exact_form_verified,
                "form_filling_supported": adapter.form_filling_supported,
                "submission_supported": adapter.submission_supported,
                "employer_receipt_verified": adapter.employer_receipt_verified,
                "classification": tier,
            }
        )
    return rows
