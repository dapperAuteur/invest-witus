"""The waitlist form: name and email, nothing more."""

from django import forms

from invest_witus_site.reports.forms import inbox_email


class WaitlistForm(forms.Form):
    name = forms.CharField(label="Name", max_length=120)
    email = forms.EmailField(label="Email", max_length=254)
    # A honeypot. People never see this field (the stylesheet hides it and it is skipped by
    # keyboard); bots fill in every field they find. A filled value means "not a person".
    website = forms.CharField(
        required=False,
        label="Leave this field empty",
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )

    def clean_email(self) -> str:
        # Chapter 13 copies each signup to WitUS Inbox, whose email rule is stricter than
        # Django's; an address it would refuse is refused here, where the person can fix it.
        return inbox_email(self.cleaned_data.get("email"))

    def is_bot(self) -> bool:
        return bool(self.cleaned_data.get("website"))
