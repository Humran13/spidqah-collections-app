from flask_wtf import FlaskForm
from wtforms import StringField, SelectField, DateField, TextAreaField, IntegerField, BooleanField
from wtforms.validators import DataRequired, Optional, Length, NumberRange

COLLECTION_TYPE_CHOICES = [("MUKULULO", "Mukululo"), ("FRIDAY", "Friday"), ("SUNDAY", "Sunday")]
RECEIPT_CHOICES = [("CASH", "Cash"), ("MOBILE_MONEY", "Mobile money"), ("BANK", "Bank"), ("OTHER", "Other")]


class HistoricalEntryForm(FlaskForm):
    date = DateField("Date", validators=[DataRequired()])
    collection_type = SelectField("Collection", choices=COLLECTION_TYPE_CHOICES, validators=[DataRequired()])
    contributor_name = StringField("Contributor", validators=[DataRequired(), Length(max=150)])
    amount = StringField("Amount (UGX)", validators=[DataRequired()])
    note = StringField("Note", validators=[Optional(), Length(max=500)])


class EditTransactionForm(FlaskForm):
    contributor_name = StringField("Contributor", validators=[DataRequired(), Length(max=150)])
    date = DateField("Date", validators=[DataRequired()])
    collection_type = SelectField("Collection", choices=COLLECTION_TYPE_CHOICES, validators=[DataRequired()])
    amount = StringField("Amount (UGX)", validators=[DataRequired()])
    note = StringField("Note", validators=[Optional(), Length(max=500)])
    payment_method = SelectField("How was it paid?", choices=[("", "Not stated")] + RECEIPT_CHOICES, validators=[Optional()])
    reason = TextAreaField("Reason for change", validators=[Optional(), Length(max=500)])


class VoidTransactionForm(FlaskForm):
    reason = TextAreaField("Reason for deleting", validators=[Optional(), Length(max=500)])
    confirm = BooleanField("I understand this removes the entry from all totals and reports (it stays in the audit log)",
                           validators=[DataRequired()])


class SessionCloseForm(FlaskForm):
    physical_cash_counted = StringField("Cash counted (UGX) - enter 0 if none", validators=[DataRequired()])
    notes = TextAreaField("Notes", validators=[Optional(), Length(max=1000)])
