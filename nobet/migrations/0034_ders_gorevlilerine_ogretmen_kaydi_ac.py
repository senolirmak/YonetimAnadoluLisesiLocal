from django.db import migrations

# okul.models.Personel.ARSIV_DURUMLARI'nın bu migration anındaki kopyası — tarihsel
# model sınıf sabitlerini taşımadığı için burada sabitlenir.
ARSIV_DURUMLARI = ("Ayrıldı-Tayin", "Görevlendirme Sona Erdi", "Açığa Alındı", "Emekli")


def ders_gorevlilerine_ogretmen_kaydi_ac(apps, schema_editor):
    """Arşivlenmemiş ders programında dersi olan, okuldan ayrılmamış personelden
    `NobetOgretmen` kaydı olmayanlara kayıt açar.

    Personel elle eklendiğinde bu kayıt açılmadığından, dersi olduğu hâlde personel
    devamsızlığı vb. ekranlarda listelenmeyen öğretmenler oluşuyordu. Bundan sonrası
    ders programı içe aktarımında `nobet.services.ders_gorevlileri` ile sağlanır.
    """
    Personel = apps.get_model("okul", "Personel")
    NobetOgretmen = apps.get_model("nobet", "NobetOgretmen")

    eksikler = (
        Personel.objects.filter(dersprogrami__arsivlendi=False, ogretmen__isnull=True)
        .exclude(durum__in=ARSIV_DURUMLARI)
        .values_list("pk", flat=True)
        .distinct()
    )
    NobetOgretmen.objects.bulk_create(
        [NobetOgretmen(personel_id=pk) for pk in eksikler], ignore_conflicts=True
    )


class Migration(migrations.Migration):

    dependencies = [
        ("nobet", "0033_gecmis_nobet_gorevlerini_arsivle"),
        ("dersprogrami", "0015_fetyayini"),
        ("okul", "0025_sinifseviyesisorumlusu"),
    ]

    operations = [
        migrations.RunPython(ders_gorevlilerine_ogretmen_kaydi_ac, migrations.RunPython.noop),
    ]
