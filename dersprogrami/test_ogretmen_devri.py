"""Öğretmen ders devri (dersprogrami/services/ogretmen_devri.py + view)."""

import datetime

from django.test import TestCase
from django.urls import reverse

from dersprogrami.models import DersProgrami
from dersprogrami.services.ogretmen_devri import DersDevriHatasi, devir_onizleme, devri_uygula
from okul.models import VeriAktarimGecmisi
from okul.testing import (
    aktif_egitim_yili_olustur,
    ders_programi_olustur,
    kullanici_olustur,
    personel_olustur,
    sinif_sube_olustur,
)
from okul.utils import get_aktif_dp_tarihi, set_aktif_tarih

ESKI = datetime.date(2025, 9, 1)
YENI = datetime.date(2025, 10, 6)


class OgretmenDersDevriServisTests(TestCase):
    def setUp(self):
        aktif_egitim_yili_olustur("2025-2026")
        self.kaynak = personel_olustur(adi_soyadi="Kaynak Öğretmen")
        self.hedef = personel_olustur(adi_soyadi="Hedef Öğretmen")
        self.diger = personel_olustur(adi_soyadi="Diğer Öğretmen")
        self.a = sinif_sube_olustur(9, "A")
        self.b = sinif_sube_olustur(9, "B")
        self.k1 = ders_programi_olustur(self.kaynak, 1, self.a, gun="Monday")
        self.k2 = ders_programi_olustur(self.kaynak, 2, self.b, gun="Monday")
        self.k3 = ders_programi_olustur(self.kaynak, 3, self.a, gun="Tuesday")
        self.h1 = ders_programi_olustur(self.hedef, 4, self.b, gun="Monday")
        self.d1 = ders_programi_olustur(self.diger, 1, self.b, gun="Monday")
        set_aktif_tarih("ders_programi", ESKI)

    def _tum(self):
        return [self.k1.pk, self.k2.pk, self.k3.pk]

    def test_yeni_surum_olusur_ve_aktif_olur_eski_surum_korunur(self):
        sonuc = devri_uygula(self.kaynak, self.hedef, self._tum(), YENI)

        self.assertTrue(sonuc["yeni_surum"])
        self.assertEqual(sonuc["devredilen"], 3)
        self.assertEqual(get_aktif_dp_tarihi(), YENI)
        # Eski sürüm dokunulmadı
        eski = DersProgrami.objects.filter(uygulama_tarihi=ESKI)
        self.assertEqual(eski.count(), 5)
        self.assertEqual(eski.filter(ogretmen=self.kaynak).count(), 3)
        # Yeni sürüm: tüm program kopyalandı, kaynağın dersleri hedefe geçti
        yeni = DersProgrami.objects.filter(uygulama_tarihi=YENI)
        self.assertEqual(yeni.count(), 5)
        self.assertFalse(yeni.filter(ogretmen=self.kaynak).exists())
        self.assertEqual(yeni.filter(ogretmen=self.hedef).count(), 4)
        self.assertEqual(yeni.filter(ogretmen=self.diger).count(), 1)
        self.assertTrue(
            yeni.filter(ogretmen=self.hedef, gun="Tuesday", ders_saati__derssaati_no=3, sinif_sube=self.a).exists()
        )
        self.assertEqual(VeriAktarimGecmisi.objects.filter(dosya_adi="ogretmen_ders_devri").count(), 1)

    def test_kismi_devir_yalnizca_secilenleri_devreder(self):
        devri_uygula(self.kaynak, self.hedef, [self.k2.pk], YENI)

        yeni = DersProgrami.objects.filter(uygulama_tarihi=YENI)
        self.assertEqual(yeni.filter(ogretmen=self.kaynak).count(), 2)
        self.assertTrue(yeni.filter(ogretmen=self.hedef, sinif_sube=self.b, ders_saati__derssaati_no=2).exists())

    def test_aktif_tarihle_ayni_tarihte_yerinde_gunceller(self):
        sonuc = devri_uygula(self.kaynak, self.hedef, self._tum(), ESKI)

        self.assertFalse(sonuc["yeni_surum"])
        self.assertEqual(DersProgrami.objects.count(), 5)
        self.assertFalse(DersProgrami.objects.filter(ogretmen=self.kaynak).exists())
        self.assertEqual(get_aktif_dp_tarihi(), ESKI)

    def test_cakisma_varsa_devir_yapilmaz(self):
        # Hedefin Pazartesi 1. saatte dersi olsun → k1 ile çakışır
        ders_programi_olustur(self.hedef, 1, self.b, gun="Monday")

        onizleme = devir_onizleme(self.kaynak, self.hedef)
        self.assertEqual(set(onizleme.cakismalar), {self.k1.pk})
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, self._tum(), YENI)
        self.assertFalse(DersProgrami.objects.filter(uygulama_tarihi=YENI).exists())
        # Çakışan ders seçimden çıkarılınca devir yapılır
        devri_uygula(self.kaynak, self.hedef, [self.k2.pk, self.k3.pk], YENI)
        self.assertEqual(get_aktif_dp_tarihi(), YENI)

    def test_aktif_tarihten_once_reddedilir(self):
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, self._tum(), ESKI - datetime.timedelta(days=1))

    def test_baska_ogretmenin_dersi_secilemez(self):
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, [self.k1.pk, self.d1.pk], YENI)
        self.assertEqual(DersProgrami.objects.get(pk=self.d1.pk).ogretmen, self.diger)

    def test_bos_secim_ve_ayni_ogretmen_reddedilir(self):
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, [], YENI)
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.kaynak, self._tum(), YENI)

    def test_ayni_tarihli_surum_varsa_reddedilir(self):
        ders_programi_olustur(self.diger, 5, self.a, uygulama_tarihi=YENI)
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, self._tum(), YENI)

    def test_araya_giren_aktif_olmayan_surum_varsa_reddedilir(self):
        ara = datetime.date(2025, 9, 15)
        ders_programi_olustur(self.diger, 5, self.a, uygulama_tarihi=ara)
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, self._tum(), YENI)
        self.assertEqual(get_aktif_dp_tarihi(), ESKI)

    def test_yalnizca_aktif_surumdeki_dersler_devredilir(self):
        # Arşivlenmiş/eski bir sürümdeki ders kaynakta olsa da devre girmez
        eski_ders = ders_programi_olustur(self.kaynak, 6, self.a, uygulama_tarihi=datetime.date(2025, 1, 6))
        with self.assertRaises(DersDevriHatasi):
            devri_uygula(self.kaynak, self.hedef, [eski_ders.pk], YENI)


class OgretmenDersDevriViewTests(TestCase):
    def setUp(self):
        aktif_egitim_yili_olustur("2025-2026")
        self.kaynak = personel_olustur(adi_soyadi="Kaynak Öğretmen")
        self.hedef = personel_olustur(adi_soyadi="Hedef Öğretmen")
        self.k1 = ders_programi_olustur(self.kaynak, 1, sinif_sube_olustur(10, "A"))
        set_aktif_tarih("ders_programi", ESKI)
        self.url = reverse("ogretmen_ders_devri")
        self.client.force_login(kullanici_olustur("mudur_yardimcisi"))

    def test_onizleme_dersleri_listeler(self):
        resp = self.client.get(self.url, {
            "kaynak": self.kaynak.pk, "hedef": self.hedef.pk, "uygulama_tarihi": YENI.isoformat(),
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([s["ders"].pk for s in resp.context["satirlar"]], [self.k1.pk])
        self.assertTrue(resp.context["satirlar"][0]["secili"])
        self.assertFalse(resp.context["yerinde"])

    def test_post_devreder(self):
        resp = self.client.post(self.url, {
            "kaynak": self.kaynak.pk, "hedef": self.hedef.pk,
            "uygulama_tarihi": YENI.isoformat(), "dersler": [self.k1.pk],
        })
        self.assertRedirects(resp, self.url)
        self.assertEqual(get_aktif_dp_tarihi(), YENI)
        self.assertTrue(DersProgrami.objects.aktif().filter(ogretmen=self.hedef).exists())

    def test_ogretmen_post_edemez(self):
        self.client.force_login(kullanici_olustur("ogretmen"))
        resp = self.client.post(self.url, {
            "kaynak": self.kaynak.pk, "hedef": self.hedef.pk,
            "uygulama_tarihi": YENI.isoformat(), "dersler": [self.k1.pk],
        })
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(get_aktif_dp_tarihi(), ESKI)
