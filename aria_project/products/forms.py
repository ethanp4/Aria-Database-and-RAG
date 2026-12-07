import re
from decimal import Decimal

from django import forms
from django.contrib.staticfiles import finders
from django.db.models import Count
from django.core.validators import MinValueValidator

from .models import Category, InventoryMovement, Product

IMAGE_PATH = re.compile(r'^img/[A-Za-z0-9_/-]+\.(?:png|jpe?g|webp|svg)$')


class CategoryChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        item_word = 'item' if obj.product_count == 1 else 'items'
        return f'{obj.name} ({obj.product_count} {item_word})'


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ('name', 'nav_label', 'position', 'description')
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'nav_label': forms.TextInput(attrs={'class': 'form-control'}),
            'position': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
            'description': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 4,
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['position'].required = False  # blank keeps the model default (after the others)

    def clean_position(self):
        position = self.cleaned_data.get('position')
        return Category._meta.get_field('position').default if position is None else position


class BrowseFiltersForm(forms.Form):
    PAGE_SIZE_CHOICES = (
        ('10', '10 per page'),
        ('20', '20 per page'),
        ('50', '50 per page'),
        ('100', '100 per page'),
    )
    SORT_CHOICES = (
        ('name', 'Name'),
        ('price_low', 'Price: low to high'),
        ('price_high', 'Price: high to low'),
    )

    q = forms.CharField(
        required=False,
        label='Search products',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Search products...',
            'aria-label': 'Search products',
        }),
    )
    category = CategoryChoiceField(
        queryset=Category.objects.none(),
        required=False,
        label='Category',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    min_price = forms.DecimalField(
        required=False,
        label='Minimum price',
        validators=[MinValueValidator(0)],
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'min': '0',
            'step': '0.01',
        }),
    )
    max_price = forms.DecimalField(
        required=False,
        label='Maximum price',
        validators=[MinValueValidator(0)],
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'min': '0',
            'step': '0.01',
        }),
    )
    in_stock = forms.BooleanField(
        required=False,
        label='In stock only',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    sort = forms.ChoiceField(
        required=False,
        label='Sort by',
        choices=SORT_CHOICES,
        initial='name',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    per_page = forms.ChoiceField(
        required=False,
        label='Results per page',
        choices=PAGE_SIZE_CHOICES,
        initial='20',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = Category.objects.annotate(
            product_count=Count('product'),
        ).order_by('name')

    def clean(self):
        cleaned_data = super().clean()
        min_price = cleaned_data.get('min_price')
        max_price = cleaned_data.get('max_price')
        if min_price is not None and max_price is not None and min_price > max_price:
            self.add_error('max_price', 'Maximum price must be at least the minimum price.')
        return cleaned_data


class ProductForm(forms.ModelForm):
    inventory_reason = forms.ChoiceField(
        choices=[('', 'Select a reason')],
        required=False,
        label='Reason for stock change',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    category = CategoryChoiceField(
        queryset=Category.objects.none(),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    # stock shown when the edit page was rendered; a mismatch means a sale happened since
    original_stock = forms.IntegerField(widget=forms.HiddenInput)
    # price shown when the page was rendered; a mismatch means someone (e.g. Set price) changed it since
    original_price = forms.DecimalField(max_digits=10, decimal_places=2, widget=forms.HiddenInput)

    class Meta:
        model = Product
        fields = (
            'sku',
            'name',
            'description',
            'category',
            'unit_price',
            'cost',
            'currency',
            'stock_quantity',
            'reorder_level',
            'is_active',
            'image',
            'attributes',
            'size_chart',
        )
        labels = {  # Figma Admin Product edit copy
            'sku': 'SKU',
            'reorder_level': 'Reorder point',
            'is_active': 'Show in shop',
        }
        help_texts = {
            'cost': 'What one unit costs Aria. Staff and admin only; never shown in the shop.',
            'image': 'Static path of the photo, e.g. img/photos/fins.png. Leave empty for a placeholder.',
            'attributes': 'JSON object of catalogue facts, e.g. {"thickness_mm": 5, "colour": "black"}.',
            'size_chart': 'JSON list of rows that share the same keys, e.g. '
                          '[{"size": "M", "chest_cm": "96-101"}]. Leave empty if the item has no sizes.',
        }
        widgets = {
            'sku': forms.TextInput(attrs={'class': 'form-control'}),
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 4,
            }),
            'unit_price': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
            }),
            'currency': forms.TextInput(attrs={
                'class': 'form-control',
                'maxlength': '3',
            }),
            'stock_quantity': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
            }),
            'reorder_level': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
            }),
            'is_active': forms.CheckboxInput(attrs={
                'class': 'form-check-input',
            }),
            'cost': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
            }),
            'image': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'img/photos/fins.png'}),
            'attributes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'size_chart': forms.Textarea(attrs={'class': 'form-control', 'rows': 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            self.fields.pop('inventory_reason')
            self.fields.pop('original_stock')
            self.fields.pop('original_price')
        else:
            self.fields['original_stock'].initial = self.instance.stock_quantity
            self.fields['original_price'].initial = self.instance.unit_price
        self.fields['cost'].required = False
        # every price is CAD (multicurrency is out of scope): shown, never editable
        self.fields['currency'].disabled = True
        # Query the number of products in that category for displaying in the dropdown
        self.fields['category'].queryset = Category.objects.annotate(
            product_count=Count('product'),
        ).order_by('name')

        if 'inventory_reason' in self.fields:
            self.fields['inventory_reason'].choices = [
                ('', 'Select a reason'),
                *[
                    (value, label)
                    for value, label in InventoryMovement.Reason.choices
                ],
            ]

    # optional on the form (older clients don't send it): blank keeps the current cost
    def clean_cost(self):
        cost = self.cleaned_data.get('cost')
        if cost is None:
            return self.instance.cost if self.instance.cost is not None else Decimal('0.00')
        return cost

    # a static file path under img/ only: rendered with {% static %}, never a URL
    def clean_image(self):
        image = (self.cleaned_data.get('image') or '').strip()
        if not image:
            return ''
        if (not IMAGE_PATH.match(image)) or '..' in image:
            raise forms.ValidationError('Use a static image path like img/photos/fins.png.')
        if not finders.find(image):
            # production serves hashed names from the collectstatic manifest; a path that isn't a
            # static file would have no entry (core/storage.py falls back, but the photo is broken)
            raise forms.ValidationError(f'There is no static file at {image}. Check the spelling and folder.')
        return image

    def clean_attributes(self):
        attributes = self.cleaned_data.get('attributes')
        if attributes in (None, ''):
            return {}
        if not isinstance(attributes, dict) or not all(
                isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in attributes.values()):
            raise forms.ValidationError('Use a JSON object of names and plain values, e.g. {"colour": "black"}.')
        return attributes

    def clean_size_chart(self):
        chart = self.cleaned_data.get('size_chart')
        if chart in (None, '', []):
            return None
        if (not isinstance(chart, list) or not all(isinstance(r, dict) for r in chart)
                or len({frozenset(r) for r in chart}) != 1):  # same keys, any order
            raise forms.ValidationError('Use a JSON list of rows that all have the same keys.')
        return chart

    # on edit, self.instance must be the row locked by the view (select_for_update)
    def clean(self):
        cleaned_data = super().clean()
        stock_quantity = cleaned_data.get('stock_quantity')
        current_quantity = self.instance.stock_quantity
        original_stock = cleaned_data.get('original_stock')
        if original_stock is not None and original_stock != current_quantity:
            # show the current stock so the next save starts from it
            self.data = self.data.copy()
            self.data[self.add_prefix('stock_quantity')] = current_quantity
            self.data[self.add_prefix('original_stock')] = current_quantity
            raise forms.ValidationError(
                f'Stock changed since you opened this page (now {current_quantity}). '
                'Review and save again.'
            )
        current_price = self.instance.unit_price
        original_price = cleaned_data.get('original_price')
        if original_price is not None and original_price != current_price:
            # a Set price (or another edit) landed since this page was opened: don't silently revert it
            self.data = self.data.copy()
            self.data[self.add_prefix('unit_price')] = current_price
            self.data[self.add_prefix('original_price')] = current_price
            raise forms.ValidationError(
                f'The price changed since you opened this page (now {current_price}). '
                'Review and save again.'
            )
        if (
            not self.instance._state.adding
            and stock_quantity is not None
            and stock_quantity != current_quantity
            and not cleaned_data.get('inventory_reason')
        ):
            self.add_error(
                'inventory_reason',
                'Select a reason when changing stock quantity.',
            )
        return cleaned_data
