"""Admin pricing forms (server-side validation; products/services.py validates again)."""
import uuid

from django import forms
from django.utils import timezone

from products.models import Category, Product
from products.services import MAX_PERCENT, MIN_PERCENT

DATETIME_FORMATS = ['%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M', '%Y-%m-%d']
MAX_SALE_PRODUCTS = 200


class SetPriceForm(forms.Form):
    new_price = forms.DecimalField(label='New price (CAD)', min_value=0, max_digits=10, decimal_places=2,
                                   error_messages={'min_value': 'The price can’t be negative.'})
    expected_price = forms.DecimalField(widget=forms.HiddenInput, min_value=0, max_digits=10,
                                        decimal_places=2)


class SaleForm(forms.Form):
    SCOPES = (('products', 'Chosen products'), ('category', 'A whole category'))

    name = forms.CharField(label='Sale name (shown to shoppers)', max_length=120)
    percent_off = forms.IntegerField(label='Discount (% off)', min_value=MIN_PERCENT, max_value=MAX_PERCENT,
                                     error_messages={
                                         'min_value': f'Use {MIN_PERCENT}–{MAX_PERCENT}%% off.',
                                         'max_value': f'Use {MIN_PERCENT}–{MAX_PERCENT}%% off.'})
    starts_at = forms.DateTimeField(label='Starts', input_formats=DATETIME_FORMATS,
                                    widget=forms.DateTimeInput(attrs={'type': 'datetime-local'},
                                                               format='%Y-%m-%dT%H:%M'))
    ends_at = forms.DateTimeField(label='Ends', input_formats=DATETIME_FORMATS,
                                  widget=forms.DateTimeInput(attrs={'type': 'datetime-local'},
                                                             format='%Y-%m-%dT%H:%M'))
    scope = forms.ChoiceField(label='What’s on sale', choices=SCOPES, widget=forms.RadioSelect,
                              initial='products')
    category = forms.ModelChoiceField(label='Category', queryset=Category.objects.order_by('name'),
                                      required=False, empty_label='Choose a category')
    products = forms.ModelMultipleChoiceField(queryset=Product.objects.filter(is_active=True),
                                              required=False, widget=forms.CheckboxSelectMultiple)
    submission_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)

    def clean_products(self):
        products = self.cleaned_data['products']
        if len(products) > MAX_SALE_PRODUCTS:
            raise forms.ValidationError(f'Choose at most {MAX_SALE_PRODUCTS} products, or use a category.')
        return products

    def clean(self):
        data = super().clean()
        start, end = data.get('starts_at'), data.get('ends_at')
        if start and end:
            if end <= start:
                self.add_error('ends_at', 'The sale must end after it starts.')
            elif end <= timezone.now():
                self.add_error('ends_at', 'The end date has already passed.')
        scope = data.get('scope')
        if scope == 'category' and not data.get('category'):
            self.add_error('category', 'Choose a category.')
        if scope == 'products' and not data.get('products'):
            self.add_error('products', 'Choose at least one product.')
        return data
