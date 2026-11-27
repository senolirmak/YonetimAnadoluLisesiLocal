from django import forms
from django.utils import timezone

from okul.models import Personel, SinifSube
from veriaktar.forms import DersProgramiImportForm


class SinifSubeSecimForm(forms.Form):
    sinif_sube = forms.ModelChoiceField(
        queryset=SinifSube.objects.order_by("sinif", "sube"),
        label="Sınıf / Şube",
        empty_label="-- Sınıf seçiniz --",
        required=False,
        widget=forms.Select(attrs={"class": "form-select", "onchange": "this.form.submit()"}),
    )


class FetSonucYukleForm(forms.Form):
    uygulama_tarihi = forms.DateField(
        label="Yeni Programın Uygulama Tarihi",
        widget=forms.DateInput(attrs={"type": "date", "class": "vDateField"}, format="%Y-%m-%d"),
        help_text="FET sonucu bu tarihli yeni bir program sürümü olarak kaydedilir.",
    )
    dosya = forms.FileField(
        label="FET Sonuç Dosyası (..._data_and_timetable.fet)",
        widget=forms.ClearableFileInput(attrs={"accept": ".fet"}),
    )


class FetPaketYukleForm(forms.Form):
    paket = forms.FileField(
        label="FET Paketi (.zip)",
        widget=forms.ClearableFileInput(attrs={"accept": ".zip"}),
        help_text="FET bilgisayarında 'Paketi indir' ile alınan dosya (ağdan gönderilemediğinde).",
    )


class OgretmenDersDevriForm(forms.Form):
    """Öğretmen ders devri — kaynak yalnızca aktif programda dersi olanlardan, hedef
    görevdeki personelden seçilir (bkz. dersprogrami/services/ogretmen_devri.py)."""

    kaynak = forms.ModelChoiceField(
        queryset=Personel.objects.none(),
        label="Dersleri Devredecek Öğretmen",
        empty_label="-- Öğretmen seçiniz --",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    hedef = forms.ModelChoiceField(
        queryset=Personel.objects.none(),
        label="Dersleri Devralacak Öğretmen",
        empty_label="-- Öğretmen seçiniz --",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    uygulama_tarihi = forms.DateField(
        label="Devir Tarihi",
        widget=forms.DateInput(attrs={"type": "date", "class": "vDateField"}, format="%Y-%m-%d"),
        help_text=(
            "Devir bu tarihten itibaren geçerli yeni bir program sürümü olarak kaydedilir; "
            "önceki günler eski öğretmende kalır. Aktif programın tarihi seçilirse aktif "
            "sürüm yerinde düzeltilir."
        ),
    )

    def __init__(self, *args, **kwargs):
        from dersprogrami.models import DersProgrami

        super().__init__(*args, **kwargs)
        kaynak_idleri = DersProgrami.objects.aktif().values_list("ogretmen_id", flat=True)
        self.fields["kaynak"].queryset = Personel.objects.filter(pk__in=kaynak_idleri).order_by("adi_soyadi")
        self.fields["hedef"].queryset = Personel.objects.gorevde().order_by("adi_soyadi")
        self.fields["uygulama_tarihi"].initial = timezone.localdate()

    def clean(self):
        veri = super().clean()
        if veri.get("kaynak") and veri.get("kaynak") == veri.get("hedef"):
            self.add_error("hedef", "Kaynak ve hedef öğretmen aynı olamaz.")
        return veri


__all__ = [
    "DersProgramiImportForm",
    "FetPaketYukleForm",
    "FetSonucYukleForm",
    "OgretmenDersDevriForm",
    "SinifSubeSecimForm",
]
