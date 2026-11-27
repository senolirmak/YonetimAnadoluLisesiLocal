"""Aktif ders programında bir öğretmenin derslerini (tamamını ya da seçilenleri) başka
bir öğretmene devretme.

Geçmişi korumak için devir, varsayılan olarak aktif programın YENİ bir sürümü
(`uygulama_tarihi` = devir tarihi) olarak yazılır: aktif sürümün tüm kayıtları
kopyalanır, kopyada seçilen derslerin öğretmeni hedef öğretmen yapılır ve yeni sürüm
aktif ders programı olur. Eski sürüm olduğu gibi kalır — ek ders, ders defteri ve
geçmiş raporlar devir tarihinden önceki günler için eski öğretmeni görmeye devam eder.

Devir tarihi aktif sürümün tarihiyle aynıysa kayıtlar yerinde güncellenir (aktif
sürümün başından itibaren geçerli bir düzeltme — örn. yanlış yüklenmiş bir program).
"""

from __future__ import annotations

from dataclasses import dataclass, field


class DersDevriHatasi(Exception):
    pass


@dataclass
class DevirOnizleme:
    aktif_tarih: object
    dersler: list = field(default_factory=list)  # kaynak öğretmenin aktif dersleri
    cakismalar: dict = field(default_factory=dict)  # ders pk → hedefin o saatteki dersi


def kaynak_dersleri(kaynak):
    """Kaynak öğretmenin aktif ders programındaki dersleri (gün/saat sırasıyla)."""
    from dersprogrami.models import GUNLER, DersProgrami

    sira = {kod: i for i, (kod, _) in enumerate(GUNLER)}
    dersler = list(
        DersProgrami.objects.aktif()
        .filter(ogretmen=kaynak)
        .select_related("ders", "sinif_sube", "ders_saati")
    )
    dersler.sort(key=lambda d: (sira.get(d.gun, 99), d.ders_saati.derssaati_no if d.ders_saati else 99))
    return dersler


def _cakismalar(hedef, dersler):
    """Hedef öğretmenin, devredilecek derslerle aynı gün ve ders saatindeki aktif dersleri."""
    from dersprogrami.models import DersProgrami

    hedef_dersleri = {}
    for d in (
        DersProgrami.objects.aktif()
        .filter(ogretmen=hedef)
        .select_related("ders", "sinif_sube", "ders_saati")
    ):
        hedef_dersleri.setdefault((d.gun, d.ders_saati_id), d)
    return {
        d.pk: hedef_dersleri[(d.gun, d.ders_saati_id)]
        for d in dersler
        if (d.gun, d.ders_saati_id) in hedef_dersleri
    }


def devir_onizleme(kaynak, hedef):
    from okul.utils import get_aktif_dp_tarihi

    dersler = kaynak_dersleri(kaynak)
    return DevirOnizleme(
        aktif_tarih=get_aktif_dp_tarihi(),
        dersler=dersler,
        cakismalar=_cakismalar(hedef, dersler) if hedef else {},
    )


def devri_uygula(kaynak, hedef, ders_idleri, uygulama_tarihi, kullanici=None) -> dict:
    """Seçilen dersleri `hedef`e devreder; bkz. modül açıklaması.

    Dönen sözlük: {"devredilen", "uygulama_tarihi", "yeni_surum"}.
    """
    from django.db import transaction

    from dersprogrami.models import DersProgrami
    from okul.models import AktifVeriKonfigurasyonu, VeriAktarimGecmisi
    from okul.utils import donem_tarihe_gore, get_aktif_dp_tarihi

    if kaynak.pk == hedef.pk:
        raise DersDevriHatasi("Kaynak ve hedef öğretmen aynı olamaz.")

    aktif_tarih = get_aktif_dp_tarihi()
    if aktif_tarih is None:
        raise DersDevriHatasi("Aktif bir ders programı yok.")
    if uygulama_tarihi < aktif_tarih:
        raise DersDevriHatasi(
            f"Devir tarihi aktif programın tarihinden ({aktif_tarih:%d.%m.%Y}) önce olamaz."
        )

    ders_idleri = {int(i) for i in ders_idleri}
    if not ders_idleri:
        raise DersDevriHatasi("Devredilecek ders seçilmedi.")
    dersler = [d for d in kaynak_dersleri(kaynak) if d.pk in ders_idleri]
    if len(dersler) != len(ders_idleri):
        raise DersDevriHatasi(
            "Seçilen derslerin bir kısmı kaynak öğretmenin aktif programında yok. "
            "Sayfayı yenileyip tekrar deneyin."
        )
    cakismalar = _cakismalar(hedef, dersler)
    if cakismalar:
        raise DersDevriHatasi(
            f"{hedef.adi_soyadi} seçilen derslerin {len(cakismalar)} tanesiyle aynı saatte "
            "başka bir derse giriyor. Çakışan dersleri seçimden çıkarın."
        )

    yeni_surum = uygulama_tarihi > aktif_tarih
    if yeni_surum:
        if DersProgrami.objects.filter(uygulama_tarihi=uygulama_tarihi).exists():
            raise DersDevriHatasi(
                f"{uygulama_tarihi:%d.%m.%Y} tarihli bir ders programı sürümü zaten var. "
                "Farklı bir devir tarihi seçin."
            )
        araya_giren = (
            DersProgrami.objects.filter(
                arsivlendi=False,
                uygulama_tarihi__gt=aktif_tarih,
                uygulama_tarihi__lt=uygulama_tarihi,
            )
            .order_by("uygulama_tarihi")
            .values_list("uygulama_tarihi", flat=True)
            .first()
        )
        if araya_giren:
            raise DersDevriHatasi(
                f"Aktif program ile devir tarihi arasında henüz aktif yapılmamış "
                f"{araya_giren:%d.%m.%Y} tarihli bir sürüm var; devir onu geçersiz kılardı. "
                "Önce o sürümü aktif yapın ya da daha erken bir devir tarihi seçin."
            )

    with transaction.atomic():
        if yeni_surum:
            donem = donem_tarihe_gore(uygulama_tarihi)
            kopyalar = []
            for d in DersProgrami.objects.aktif():
                kopyalar.append(DersProgrami(
                    gun=d.gun,
                    ders_id=d.ders_id,
                    sinif_sube_id=d.sinif_sube_id,
                    ders_saati_id=d.ders_saati_id,
                    ogretmen_id=hedef.pk if d.pk in ders_idleri else d.ogretmen_id,
                    uygulama_tarihi=uygulama_tarihi,
                    egitim_yili=donem.egitim_yili if donem else d.egitim_yili,
                    donem=donem or d.donem,
                ))
            DersProgrami.objects.bulk_create(kopyalar)
            AktifVeriKonfigurasyonu.objects.update_or_create(
                veri_turu="ders_programi", defaults={"uygulama_tarihi": uygulama_tarihi}
            )
            kayit_sayisi = len(kopyalar)
        else:
            DersProgrami.objects.filter(pk__in=ders_idleri).update(ogretmen=hedef)
            kayit_sayisi = len(ders_idleri)

        VeriAktarimGecmisi.objects.create(
            dosya_turu="ders_programi",
            dosya_adi="ogretmen_ders_devri",
            uygulama_tarihi=uygulama_tarihi,
            kullanici=kullanici,
            kayit_sayisi=kayit_sayisi,
            hata_sayisi=0,
            durum="basarili",
            notlar=(
                f"Öğretmen ders devri: {kaynak.adi_soyadi} → {hedef.adi_soyadi}, "
                f"{len(dersler)} ders "
                + ("(yeni program sürümü)." if yeni_surum else "(aktif sürüm yerinde güncellendi).")
            ),
        )

    return {"devredilen": len(dersler), "uygulama_tarihi": uygulama_tarihi, "yeni_surum": yeni_surum}
