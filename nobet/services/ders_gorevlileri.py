"""Ders görevi olan personelin `NobetOgretmen` kaydını garanti eder.

Personel devamsızlığı, ders doldurma vb. ekranlar öğretmen listesini `NobetOgretmen`
tablosundan alır; bu tablo "ders görevi olan öğretmenler"dir. Personel elle (Okul
Yönetimi → Personel) eklendiğinde bu kayıt açılmaz — ders programı içe aktarılırken
(Excel veya FET yayını) dersi olan her personel için burada açılır. Dersi olmayan
personel (örn. rehber öğretmen) bilerek dışarıda kalır.
"""

from nobet.models import NobetOgretmen


def ders_gorevlilerine_ogretmen_kaydi_ac(personel_idleri) -> int:
    """Verilen personel id'lerinden `NobetOgretmen` kaydı olmayanlara kayıt açar.

    Döner: yeni açılan kayıt sayısı.
    """
    idler = set(personel_idleri)
    mevcut = set(
        NobetOgretmen.objects.filter(personel_id__in=idler).values_list("personel_id", flat=True)
    )
    yeniler = [NobetOgretmen(personel_id=pid) for pid in idler - mevcut]
    NobetOgretmen.objects.bulk_create(yeniler, ignore_conflicts=True)
    return len(yeniler)
