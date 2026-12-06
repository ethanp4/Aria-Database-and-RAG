import re

from django import forms

from .models import SupportMessage

MAX_BODY = 2000
# "AR-000123", "ar 123" or "123"
_ORDER_REF = re.compile(r'^\s*(?:AR[\s-]*)?0*(\d{1,12})\s*$', re.IGNORECASE)


def parse_order_reference(value):
    """Order id from a typed order number, or None."""
    match = _ORDER_REF.match(value or '')
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


class ContactForm(forms.Form):
    name = forms.CharField(max_length=200, widget=forms.TextInput(attrs={'autocomplete': 'name'}))
    email = forms.EmailField(max_length=254, widget=forms.EmailInput(attrs={'autocomplete': 'email'}))
    order_reference = forms.CharField(
        label='Order number (optional)', max_length=20, required=False,
        widget=forms.TextInput(attrs={'placeholder': 'AR-000123'}))
    subject = forms.ChoiceField(label='Topic', choices=SupportMessage.Subject.choices,
                                initial=SupportMessage.Subject.OTHER)
    body = forms.CharField(
        label='How can we help?', max_length=MAX_BODY,
        widget=forms.Textarea(attrs={'rows': 4, 'aria-describedby': 'contact-note'}))
    submission_key = forms.UUIDField(widget=forms.HiddenInput)

    def clean_order_reference(self):
        value = self.cleaned_data['order_reference'].strip()
        if value and parse_order_reference(value) is None:
            raise forms.ValidationError('Enter an order number like AR-000123, or leave it empty.')
        return value.upper()

    def clean_body(self):
        body = self.cleaned_data['body'].strip()
        if not body:
            raise forms.ValidationError('Please tell us how we can help.')
        return body
