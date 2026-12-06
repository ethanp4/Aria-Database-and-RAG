from django import forms

from core.forms import parse_order_reference

from orders.models import Carrier, Order


class OrderLookupForm(forms.Form):
    # "AR-000123" as printed on the confirmation, or just the number
    order_number = forms.CharField(max_length=20)
    email = forms.EmailField()

    def clean_order_number(self):
        order_id = parse_order_reference(self.cleaned_data['order_number'])
        if order_id is None or order_id > 2**62:
            raise forms.ValidationError('Enter the order number from your confirmation, e.g. AR-000123.')
        return order_id


class MarkShippedForm(forms.Form):
    carrier = forms.ModelChoiceField(queryset=Carrier.objects.order_by('name'))
    tracking_number = forms.CharField(max_length=100)


PAYMENT_FILTERS = [
    ('', 'All payments'),
    ('paid', 'Paid'),
    ('refunded', 'Refunded (part or all)'),
    ('pending', 'Processing'),
    ('failed', 'Failed or declined'),
]


class StaffOrderFilterForm(forms.Form):
    q = forms.CharField(required=False, max_length=100, label='Search')
    status = forms.ChoiceField(required=False, choices=[('', 'All statuses'), *Order.Status.choices])
    payment = forms.ChoiceField(required=False, choices=PAYMENT_FILTERS)
    date_from = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    date_to = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
