"""Ders görevi olan personelin `NobetOgretmen` kaydının garanti edilmesi.

Bkz. nobet/services/ders_gorevlileri.py — elle eklenmiş (NobetOgretmen kaydı olmayan)
ama dersi olan öğretmen, ders programı aktarıldıktan sonra personel devamsızlığı
formunda listelenmeli; dersi olmayan personel (örn. rehber öğretmen) listelenmemeli.
"""

import datetime

import pandas as pd
from django.test import TestCase

from nobet.models import NobetOgretmen
from nobet.services.ders_gorevlileri import ders_gorevlilerine_ogretmen_kaydi_ac
from okul.models import DersSaatleri, SinifSube
from okul.testing import nobet_ogretmen_olustur, personel_olustur
from personeldevamsizlik.forms import DevamsizlikForm
from utility.services.main_services import EOkulVeriAktar


class DersGorevlileriServisTestCase(TestCase):
    def test_eksik_kayit_acilir_mevcut_tekrarlanmaz(self):
        eksik = personel_olustur()
        mevcut = nobet_ogretmen_olustur().personel

        acilan = ders_gorevlilerine_ogretmen_kaydi_ac([eksik.pk, mevcut.pk, eksik.pk])

        self.assertEqual(acilan, 1)
        self.assertTrue(NobetOgretmen.objects.filter(personel=eksik).exists())
        self.assertEqual(NobetOgretmen.objects.filter(personel=mevcut).count(), 1)

    def test_bos_liste(self):
        self.assertEqual(ders_gorevlilerine_ogretmen_kaydi_ac([]), 0)


class ExcelDersProgramiAktarimiTestCase(TestCase):
    def setUp(self):
        DersSaatleri.objects.get_or_create(
            derssaati_no=1,
            defaults={
                "derssaati_baslangic": datetime.time(8, 30),
                "derssaati_bitis": datetime.time(9, 10),
            },
        )
        SinifSube.objects.get_or_create(sinif=9, sube="A")
        # Okul Yönetimi → Personel ekranından elle eklenmiş gibi: NobetOgretmen kaydı yok.
        self.dersi_olan = personel_olustur(adi_soyadi="ELLE EKLENMİŞ ÖĞRETMEN")
        self.rehber = personel_olustur(adi_soyadi="REHBER ÖĞRETMEN", gorev_tipi="Rehberlik")

    def _aktar(self):
        df = pd.DataFrame([{
            "ders_ogretmeni": self.dersi_olan.adi_soyadi,
            "uygulama_tarihi": "2026-09-28",
            "sinif": 9,
            "sube": "A",
            "ders_saati": 1,
            "ders_adi": "İNGİLİZCE",
            "gun": "Monday",
        }])
        return EOkulVeriAktar().save_yeni_veri_DersProgrami(df)

    def test_elle_eklenmis_dersi_olan_ogretmene_kayit_acilir(self):
        status = self._aktar()

        self.assertEqual(status["status"], "success", status["message"])
        self.assertTrue(NobetOgretmen.objects.filter(personel=self.dersi_olan).exists())
        self.assertFalse(NobetOgretmen.objects.filter(personel=self.rehber).exists())

    def test_devamsizlik_formunda_yalnizca_dersi_olan_listelenir(self):
        self._aktar()

        secenekler = DevamsizlikForm().fields["ogretmen"].queryset
        personeller = set(secenekler.values_list("personel_id", flat=True))
        self.assertIn(self.dersi_olan.pk, personeller)
        self.assertNotIn(self.rehber.pk, personeller)
