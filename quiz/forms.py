from django import forms

from .models import Document


class DocumentCreateForm(forms.ModelForm):
    """Form for creating a new quiz document."""

    class Meta:
        model = Document
        fields = ("title",)
        widgets = {
            "title": forms.TextInput(
                attrs={"placeholder": "e.g. Distributed Systems Chapter 3", "maxlength": 255}
            )
        }


class TestConfigureForm(forms.Form):
    """Configuration options for generating a quiz session."""

    TEST_MODE_CHOICES = [
        ("practice", "Practice Mode (Learn as you go)"),
        ("exam", "Exam Mode (Real Test)"),
    ]
    NEGATIVE_MARKING_CHOICES = [
        ("0", "No Negative Marking (0)"),
        ("0.25", "-0.25 Marks (Banking / SSC Standard)"),
        ("0.33", "-0.33 Marks (UPSC / RRB 1/3rd)"),
        ("0.5", "-0.50 Marks (SSC CGL Tier-1)"),
        ("1.0", "-1.00 Marks (JEE / NEET / GATE)"),
    ]

    question_count = forms.CharField(
        initial="10",
        label="Number of Questions",
    )
    test_mode = forms.ChoiceField(
        choices=TEST_MODE_CHOICES,
        initial="exam",
        label="Test Mode",
        widget=forms.RadioSelect,
    )
    negative_marking = forms.ChoiceField(
        choices=NEGATIVE_MARKING_CHOICES,
        initial="0",
        required=False,
        label="Negative Marking",
    )
    shuffle = forms.BooleanField(
        required=False,
        initial=True,
        label="Shuffle Questions",
    )

    def clean_negative_marking(self):
        raw = str(self.cleaned_data.get("negative_marking") or "0").strip()
        try:
            val = float(raw)
        except ValueError as exc:
            raise forms.ValidationError("Invalid negative marking value.") from exc
        if val not in {0.0, 0.25, 0.33, 0.5, 1.0}:
            raise forms.ValidationError("Select a supported negative marking scheme.")
        return val

    def clean_question_count(self):
        raw = str(self.cleaned_data["question_count"]).strip().lower()
        if raw == "all":
            return "all"
        if raw.isdigit() and int(raw) >= 1:
            return raw
        raise forms.ValidationError("Select a valid positive number of questions or 'all'.")
