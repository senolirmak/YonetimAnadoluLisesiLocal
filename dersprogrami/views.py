from collections import defaultdict
from datetime import datetime, time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from nobet.models import NobetAtanamayan, NobetGecmisi, NobetPersonel
from okul.auth import (
    is_ust_yonetici,
    is_yonetici,
    ust_yonetici_required,
    yonetici_required,
)
from personeldevamsizlik.models import Devamsizlik
from utility.constants import WEEKDAY_TO_DB as _WEEKDAY_TO_DB
from veriaktar.forms import DersProgramiImportForm

from .forms import FetPaketYukleForm, FetSonucYukleForm, OgretmenDersDevriForm, SinifSubeSecimForm
from .models import DersProgrami, FetYayini

# ─────────────────────────────────────────────
# MultipleTeacherDersProxy — şablon yardımcısı
# ─────────────────────────────────────────────


class MultipleTeacherDersProxy:
    """
    Aynı ders saatinde birden fazla öğretmenin atanmış olması durumunda,
    şablona tek bir ders nesnesi gibi davranıp öğretmen (ve varsa ders)
    isimlerini virgülle birleştirerek sunan yardımcı sınıf.
    """

    def __init__(
        self, matches, nobetci_ogretmen=None, atanamayan=False, devamsiz_map=None, ders_saati=None
    ):
        self.matches = matches
        self.first = matches[0]
        self.nobetci_ogretmen = nobetci_ogretmen
        self.atanamayan = atanamayan
        self.devamsiz_map = devamsiz_map or {}
        self.ders_saati = ders_saati

    @property
    def ders_adi(self):
        dersler = []
        for m in self.matches:
            if m.ders_adi and m.ders_adi not in dersler:
                dersler.append(m.ders_adi)
        return " / ".join(dersler) if dersler else self.first.ders_adi

    @property
    def ogretmen_detay(self):
        liste = []
        eklenen = set()
        for m in self.matches:
            if m.ogretmen and m.ogretmen.pk not in eklenen:
                eklenen.add(m.ogretmen.pk)
                neden = self.devamsiz_map.get((m.ogretmen.pk, self.ders_saati))
                liste.append({"adi_soyadi": m.ogretmen.adi_soyadi, "devamsiz_nedeni": neden})
        return liste

    @property
    def has_devamsiz(self):
        for ogr in self.ogretmen_detay:
            if ogr.get("devamsiz_nedeni"):
                return True
        return False

    @property
    def ogretmen(self):
        class FakeOgretmen:
            def __init__(self, parent):
                self.parent = parent

            @property
            def adi_soyadi(self):
                isimler = []
                for m in self.parent.matches:
                    if m.ogretmen and m.ogretmen.adi_soyadi not in isimler:
                        isimler.append(m.ogretmen.adi_soyadi)
                return ", ".join(isimler)

            def __str__(self):
                return self.adi_soyadi

        return FakeOgretmen(self)

    def __getattr__(self, name):
        return getattr(self.first, name)


# ─────────────────────────────────────────────
# Öğretmen Haftalık Programı (Durum)
# ─────────────────────────────────────────────


@yonetici_required
def ogretmen_program(request):
    from django.db.models import Q

    now = timezone.localtime()
    current_clock = now.time()
    tarih_degistirebilir = is_ust_yonetici(request.user)

    secilen_tarih = None
    secilen_ders_saati = None
    if tarih_degistirebilir:
        tarih_str = request.GET.get("tarih", "").strip()
        ds_str = request.GET.get("ders_saati", "").strip()
        if tarih_str:
            try:
                secilen_tarih = datetime.strptime(tarih_str, "%Y-%m-%d").date()
            except ValueError:
                pass
        if ds_str:
            try:
                val = int(ds_str)
                if 1 <= val <= 8:
                    secilen_ders_saati = val
            except (ValueError, TypeError):
                pass

    today = secilen_tarih if secilen_tarih else now.date()
    current_day_db = _WEEKDAY_TO_DB.get(today.weekday(), "Monday")

    gun_saatleri_qs = (
        DersProgrami.objects.aktif().filter(gun=current_day_db)
        .select_related("ders_saati")
        .order_by("ders_saati__derssaati_no")
    )
    seen_ds = set()
    gun_saatleri = []
    for dp in gun_saatleri_qs:
        if dp.ders_saati and dp.ders_saati_id not in seen_ds:
            seen_ds.add(dp.ders_saati_id)
            gun_saatleri.append({
                "ders_saati": dp.ders_saati.derssaati_no,
                "ders_saati_adi": dp.ders_saati.ders_adi,
                "giris_saat": dp.ders_saati.derssaati_baslangic,
                "cikis_saat": dp.ders_saati.derssaati_bitis,
            })

    auto_ders_saati = None
    _auto_giris = None
    _auto_cikis = None
    for row in gun_saatleri:
        if row["giris_saat"] <= current_clock < row["cikis_saat"]:
            auto_ders_saati = row["ders_saati"]
            _auto_giris = row["giris_saat"]
            _auto_cikis = row["cikis_saat"]
            break

    current_ders_saati = secilen_ders_saati if secilen_ders_saati else auto_ders_saati

    ders_saati_giris = None
    ders_saati_cikis = None
    if current_ders_saati:
        for row in gun_saatleri:
            if row["ders_saati"] == current_ders_saati:
                ders_saati_giris = row["giris_saat"]
                ders_saati_cikis = row["cikis_saat"]
                break

    if current_ders_saati:
        derste_personel_ids = set(
            DersProgrami.objects.aktif().filter(
                gun=current_day_db, ders_saati__derssaati_no=current_ders_saati,
            ).values_list("ogretmen_id", flat=True)
        )
    else:
        derste_personel_ids = set()

    bugun_dersi_olan_ids = set(
        DersProgrami.objects.aktif().filter(gun=current_day_db).values_list("ogretmen_id", flat=True)
    )

    devamsiz_personel_ids = set(
        Devamsizlik.objects.filter(baslangic_tarihi__lte=today)
        .filter(Q(bitis_tarihi__gte=today) | Q(bitis_tarihi__isnull=True))
        .values_list("ogretmen__personel_id", flat=True)
    )

    nobetci_atama_map = {}
    if current_ders_saati:
        gun_baslangic = timezone.make_aware(datetime.combine(today, time.min))
        gun_bitis = timezone.make_aware(datetime.combine(today, time.max))
        atamalar_qs = NobetGecmisi.objects.filter(
            tarih__range=[gun_baslangic, gun_bitis], saat=current_ders_saati, atandi=1
        ).select_related("ogretmen__personel")
        devamsiz_id_set = {a.devamsiz for a in atamalar_qs if a.devamsiz}
        devamsiz_personel_map = {
            p.pk: p for p in NobetPersonel.objects.filter(id__in=devamsiz_id_set)
        }
        for atama in atamalar_qs:
            pid = atama.ogretmen.personel.pk
            devamsiz_obj = devamsiz_personel_map.get(atama.devamsiz)
            nobetci_atama_map.setdefault(pid, []).append(
                {
                    "sinif": atama.sinif or "",
                    "devamsiz_adi": devamsiz_obj.adi_soyadi if devamsiz_obj else "",
                }
            )

    # Listelenecek öğretmenler: "Görevde" olup ya NobetOgretmen kaydı ya da aktif ders
    # programında dersi olan personel. NobetOgretmen kaydı yalnızca nöbet/personel içe
    # aktarımında oluştuğundan (örn. o sırada izinde olan) dersi olan bir öğretmen bu
    # kayıttan yoksun olabilir; yine de ekranda görünmelidir.
    ders_programi_olan_ids = DersProgrami.objects.aktif().values_list("ogretmen_id", flat=True)
    tum_ogretmenler = (
        NobetPersonel.objects.gorevde()
        .filter(Q(ogretmen__isnull=False) | Q(pk__in=ders_programi_olan_ids))
        .distinct()
        .order_by("adi_soyadi")
    )

    derste = []
    ogretmenler_odasinda = []
    derssiz = []

    for p in tum_ogretmenler:
        devamsiz = p.id in devamsiz_personel_ids
        atamalar = nobetci_atama_map.get(p.id, [])

        if devamsiz:
            derssiz.append({"personel": p, "devamsiz": True})
        elif p.id in derste_personel_ids or atamalar:
            ders_bilgisi = ""
            if p.id in derste_personel_ids:
                kayit = DersProgrami.objects.aktif().filter(
                    gun=current_day_db, ders_saati__derssaati_no=current_ders_saati, ogretmen=p
                ).select_related("ders_saati", "ders").first()
                if kayit:
                    sinif = str(kayit.sinif_sube) if kayit.sinif_sube else ""
                    ders_bilgisi = f"{sinif} – {kayit.ders_adi}".strip(" –")
            derste.append(
                {
                    "personel": p,
                    "ders_bilgisi": ders_bilgisi,
                    "nobetci_atamalar": atamalar,
                }
            )
        elif p.pk in bugun_dersi_olan_ids:
            ogretmenler_odasinda.append({"personel": p})
        else:
            derssiz.append({"personel": p, "devamsiz": False})

    context = {
        "title": "Öğretmen Durum Bilgisi",
        "derste": derste,
        "ogretmenler_odasinda": ogretmenler_odasinda,
        "derssiz": derssiz,
        "simdi": now,
        "gosterilen_tarih": today,
        "current_ders_saati": current_ders_saati,
        "auto_ders_saati": auto_ders_saati,
        "ders_saati_giris": ders_saati_giris,
        "ders_saati_cikis": ders_saati_cikis,
        "gun_saatleri": gun_saatleri,
        "tarih_degistirebilir": tarih_degistirebilir,
        "secilen_tarih_str": today.strftime("%Y-%m-%d"),
        "secilen_ders_saati": current_ders_saati,
    }
    return render(request, "dersprogrami/ogretmen_program.html", context)


# ─────────────────────────────────────────────
# Sınıf Haftalık Programı
# ─────────────────────────────────────────────


@ust_yonetici_required
def sinif_program(request):
    from collections import defaultdict

    from django.db.models import Q

    now = timezone.localtime()
    current_clock = now.time()

    secilen_tarih = None
    secilen_ders_saati = None
    secilen_sinif_id = None
    tarih_str = request.GET.get("tarih", "").strip()
    ds_str = request.GET.get("ders_saati", "").strip()
    ss_str = request.GET.get("sinif_sube", "").strip()
    if tarih_str:
        try:
            secilen_tarih = datetime.strptime(tarih_str, "%Y-%m-%d").date()
        except ValueError:
            pass
    if ds_str:
        try:
            val = int(ds_str)
            if 1 <= val <= 8:
                secilen_ders_saati = val
        except (ValueError, TypeError):
            pass
    if ss_str:
        try:
            secilen_sinif_id = int(ss_str)
        except (ValueError, TypeError):
            pass

    today = secilen_tarih if secilen_tarih else now.date()
    current_day_db = _WEEKDAY_TO_DB.get(today.weekday(), "Monday")

    tum_program = list(
        DersProgrami.objects.aktif()
        .select_related("sinif_sube", "ogretmen", "ders_saati", "ders")
        .filter(sinif_sube__isnull=False)
        .order_by("sinif_sube__sinif", "sinif_sube__sube", "ders_saati__derssaati_no")
    )

    gun_saatleri_qs = (
        DersProgrami.objects.aktif().filter(gun=current_day_db)
        .select_related("ders_saati")
        .order_by("ders_saati__derssaati_no")
    )
    seen_ds = set()
    gun_saatleri = []
    for dp in gun_saatleri_qs:
        if dp.ders_saati and dp.ders_saati_id not in seen_ds:
            seen_ds.add(dp.ders_saati_id)
            gun_saatleri.append({
                "ders_saati": dp.ders_saati.derssaati_no,
                "ders_saati_adi": dp.ders_saati.ders_adi,
                "giris_saat": dp.ders_saati.derssaati_baslangic,
                "cikis_saat": dp.ders_saati.derssaati_bitis,
            })

    auto_ders_saati = None
    for row in gun_saatleri:
        if row["giris_saat"] <= current_clock < row["cikis_saat"]:
            auto_ders_saati = row["ders_saati"]
            break

    current_ders_saati = secilen_ders_saati if secilen_ders_saati else auto_ders_saati

    ders_saati_giris = None
    ders_saati_cikis = None
    for row in gun_saatleri:
        if row["ders_saati"] == current_ders_saati:
            ders_saati_giris = row["giris_saat"]
            ders_saati_cikis = row["cikis_saat"]
            break

    GUN_DB = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    GUN_TR = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma"]

    sinif_programlari = defaultdict(list)
    sinif_obj_map = {}
    for dp in tum_program:
        if dp.sinif_sube is None:
            continue
        sinif_programlari[dp.sinif_sube.pk].append(dp)
        sinif_obj_map[dp.sinif_sube.pk] = dp.sinif_sube

    tum_siniflar = sorted(sinif_obj_map.values(), key=lambda s: (s.sinif, s.sube))

    if secilen_sinif_id is not None and secilen_sinif_id in sinif_obj_map:
        sinif_ids_sirali = [secilen_sinif_id]
    else:
        sinif_ids_sirali = []

    gun_baslangic = timezone.make_aware(datetime.combine(today, time.min))
    gun_bitis = timezone.make_aware(datetime.combine(today, time.max))
    atamalar_qs = NobetGecmisi.objects.filter(
        tarih__range=[gun_baslangic, gun_bitis], atandi=1
    ).select_related("ogretmen__personel")

    atama_map = {}
    for a in atamalar_qs:
        atama_map[(a.sinif, a.saat)] = a.ogretmen.personel.adi_soyadi

    atanamayan_qs = NobetAtanamayan.objects.filter(tarih__range=[gun_baslangic, gun_bitis])
    atanamayan_set = {(a.sinif, a.saat) for a in atanamayan_qs}

    devamsizliklar = (
        Devamsizlik.objects.filter(baslangic_tarihi__lte=today)
        .filter(Q(bitis_tarihi__gte=today) | Q(bitis_tarihi__isnull=True))
        .select_related("ogretmen__personel")
    )

    devamsiz_saatler_map = {}
    for d in devamsizliklar:
        p_id = d.ogretmen.personel.id
        neden = d.get_devamsiz_tur_display()
        if d.ders_saatleri:
            try:
                saatler = [int(h) for h in d.ders_saatleri.split(",") if h.strip().isdigit()]
                for s_saat in saatler:
                    devamsiz_saatler_map[(p_id, s_saat)] = neden
            except ValueError:
                pass
        else:
            for s_saat in range(1, 20):
                devamsiz_saatler_map[(p_id, s_saat)] = neden

    tum_ders_saatleri = sorted({dp.ders_saati.derssaati_no for dp in tum_program if dp.ders_saati})

    ders_saati_adi_map = {}
    for dp in tum_program:
        if dp.ders_saati and dp.ders_saati.derssaati_no not in ders_saati_adi_map:
            ders_saati_adi_map[dp.ders_saati.derssaati_no] = dp.ders_saati.ders_adi

    sinif_data = []
    for sid in sinif_ids_sirali:
        dersler = sinif_programlari[sid]
        s = sinif_obj_map[sid]

        aktif_ders = None
        if current_ders_saati:
            aktif_matches = [
                d for d in dersler if d.gun == current_day_db and d.ders_saati and d.ders_saati.derssaati_no == current_ders_saati
            ]
            if aktif_matches:
                nobetci = atama_map.get((str(s), current_ders_saati))
                is_atanamayan = (str(s), current_ders_saati) in atanamayan_set
                aktif_ders = MultipleTeacherDersProxy(
                    aktif_matches,
                    nobetci_ogretmen=nobetci,
                    atanamayan=is_atanamayan,
                    devamsiz_map=devamsiz_saatler_map,
                    ders_saati=current_ders_saati,
                )

        program_rows = []
        for ds in tum_ders_saatleri:
            cells = []
            for gdb in GUN_DB:
                matches = [d for d in dersler if d.ders_saati and d.ders_saati.derssaati_no == ds and d.gun == gdb]
                if matches:
                    nobetci = None
                    is_atanamayan = False
                    d_map = {}
                    if gdb == current_day_db:
                        nobetci = atama_map.get((str(s), ds))
                        is_atanamayan = (str(s), ds) in atanamayan_set
                        d_map = devamsiz_saatler_map
                    cells.append(
                        MultipleTeacherDersProxy(
                            matches,
                            nobetci_ogretmen=nobetci,
                            atanamayan=is_atanamayan,
                            devamsiz_map=d_map,
                            ders_saati=ds,
                        )
                    )
                else:
                    cells.append(None)
            program_rows.append(
                {
                    "ders_saati": ds,
                    "ders_saati_adi": ders_saati_adi_map.get(ds, f"{ds}.D"),
                    "aktif": ds == current_ders_saati,
                    "cells": cells,
                }
            )

        sinif_data.append(
            {
                "sinif_sube": s,
                "aktif_ders": aktif_ders,
                "program_rows": program_rows,
            }
        )

    context = {
        "title": "Sınıf Haftalık Programı",
        "sinif_data": sinif_data,
        "gun_tr_list": GUN_TR,
        "simdi": now,
        "gosterilen_tarih": today,
        "current_ders_saati": current_ders_saati,
        "ders_saati_giris": ders_saati_giris,
        "ders_saati_cikis": ders_saati_cikis,
        "gun_saatleri": gun_saatleri,
        "secilen_tarih_str": today.strftime("%Y-%m-%d"),
        "secilen_ders_saati": current_ders_saati,
        "tum_siniflar": tum_siniflar,
        "secilen_sinif_id": secilen_sinif_id,
    }
    return render(request, "dersprogrami/sinif_program.html", context)


# ─────────────────────────────────────────────
# Sınıf → Öğretmen Listesi
# ─────────────────────────────────────────────


@yonetici_required
def sinif_ogretmenleri(request):

    form = SinifSubeSecimForm(request.GET or None)

    secilen_sinif = None
    ogretmen_listesi = []

    if form.is_valid():
        secilen_sinif = form.cleaned_data.get("sinif_sube")

    if secilen_sinif:
        dersler = (
            DersProgrami.objects.aktif().filter(sinif_sube=secilen_sinif)
            .select_related("ogretmen", "ders_saati", "ders")
            .order_by("ogretmen__adi_soyadi", "gun", "ders_saati__derssaati_no")
        )

        # (personel_pk, ders_adi) → {personel, ders_adi, sayi}
        satir_map: dict = {}
        for ders in dersler:
            p = ders.ogretmen
            key = (p.pk, ders.ders_adi)
            if key not in satir_map:
                satir_map[key] = {"personel": p, "ders_adi": ders.ders_adi, "sayi": 0}
            satir_map[key]["sayi"] += 1

        ogretmen_listesi = sorted(
            satir_map.values(), key=lambda r: (r["personel"].adi_soyadi, r["ders_adi"])
        )

    context = {
        "title": "Sınıf Öğretmen Listesi",
        "form": form,
        "secilen_sinif": secilen_sinif,
        "ogretmen_listesi": ogretmen_listesi,
    }
    return render(request, "dersprogrami/sinif_ogretmenleri.html", context)


# ─────────────────────────────────────────────
# Ders Programı Listeleme
# ─────────────────────────────────────────────


@yonetici_required
def dersprogrami_listesi(request):
    from okul.models import EgitimOgretimYili, OkulDonem, SinifSube

    # Filtre parametreleri
    ogretmen_id = request.GET.get("ogretmen", "").strip()
    sinif_id = request.GET.get("sinif_sube", "").strip()
    gun = request.GET.get("gun", "").strip()
    yil_id = request.GET.get("yil", "").strip()
    donem_id = request.GET.get("donem", "").strip()
    tarih_str = request.GET.get("tarih", "").strip()

    secili_yil = EgitimOgretimYili.objects.filter(pk=yil_id).first() if yil_id else None
    secili_donem = OkulDonem.objects.filter(pk=donem_id).first() if donem_id else None
    secili_tarih = None
    if tarih_str:
        try:
            secili_tarih = datetime.strptime(tarih_str, "%Y-%m-%d").date()
        except ValueError:
            secili_tarih = None

    if secili_yil and secili_tarih:
        # Aynı (yıl, dönem) içinde birden fazla uygulama_tarihi (yeniden yükleme/güncelleme)
        # olabilir — tarih belirtilmişse yalnızca O SPESİFİK versiyon gösterilir, aksi hâlde
        # dönemin tüm versiyonları birleşik gelir (aşağıdaki geriye dönük dal).
        qs = DersProgrami.objects.filter(egitim_yili=secili_yil, uygulama_tarihi=secili_tarih)
        gecmis_donem_secili = True
    elif secili_yil and secili_donem:
        qs = DersProgrami.objects.filter(egitim_yili=secili_yil, donem=secili_donem)
        gecmis_donem_secili = True
    else:
        qs = DersProgrami.objects.aktif()
        gecmis_donem_secili = False

    qs = qs.select_related("ogretmen", "sinif_sube", "ders_saati", "ders").order_by(
        "ogretmen__adi_soyadi", "gun", "ders_saati__derssaati_no"
    )

    if ogretmen_id:
        try:
            qs = qs.filter(ogretmen_id=int(ogretmen_id))
        except (ValueError, TypeError):
            pass
    if sinif_id:
        try:
            qs = qs.filter(sinif_sube_id=int(sinif_id))
        except (ValueError, TypeError):
            pass
    if gun:
        qs = qs.filter(gun=gun)

    tum_ogretmenler = NobetPersonel.objects.order_by("adi_soyadi")
    tum_siniflar = SinifSube.objects.order_by("sinif", "sube")

    GUNLER = [
        ("Monday", "Pazartesi"),
        ("Tuesday", "Salı"),
        ("Wednesday", "Çarşamba"),
        ("Thursday", "Perşembe"),
        ("Friday", "Cuma"),
    ]

    donemler = (
        DersProgrami.objects.exclude(egitim_yili__isnull=True)
        .values("egitim_yili_id", "egitim_yili__egitim_yili", "donem_id", "donem__donem", "uygulama_tarihi")
        .distinct()
        .order_by("-egitim_yili__egitim_yili", "donem__donem", "uygulama_tarihi")
    )

    context = {
        "title": "Ders Programı Listesi",
        "kayitlar": qs,
        "tum_ogretmenler": tum_ogretmenler,
        "tum_siniflar": tum_siniflar,
        "gunler": GUNLER,
        "secilen_ogretmen": ogretmen_id,
        "secilen_sinif": sinif_id,
        "secilen_gun": gun,
        "donemler": donemler,
        "secili_yil_id": yil_id,
        "secili_donem_id": donem_id,
        "secili_tarih": secili_tarih,
        "secili_tarih_str": secili_tarih.isoformat() if secili_tarih else "",
        "gecmis_donem_secili": gecmis_donem_secili,
    }
    return render(request, "dersprogrami/dersprogrami_listesi.html", context)


# ─────────────────────────────────────────────
# Öğretmen Haftalık Ders Programı Tablosu
# ─────────────────────────────────────────────


@login_required
def haftalik_ders_programi(request):
    from okul.models import DersSaatleri

    from .models import GUNLER

    yonetici_mi = is_yonetici(request.user)

    secilen_personel = None
    tum_ogretmenler = None

    # Görevde olmayan (izinli, emekli, tayin vb.) personelin güncel ders programı
    # olmaz — seçim listesinde de, URL'deki ?ogretmen= ile doğrudan erişimde de
    # yalnızca görevdeki personel dikkate alınır (bkz. PersonelQuerySet.gorevde).
    if yonetici_mi:
        tum_ogretmenler = NobetPersonel.objects.gorevde().select_related("brans").order_by("adi_soyadi")
        ogretmen_id = request.GET.get("ogretmen", "").strip()
        if ogretmen_id:
            try:
                secilen_personel = tum_ogretmenler.get(pk=int(ogretmen_id))
            except (NobetPersonel.DoesNotExist, ValueError, TypeError):
                pass
    else:
        try:
            secilen_personel = request.user.personel
        except NobetPersonel.DoesNotExist:
            secilen_personel = None
        if secilen_personel is not None and secilen_personel.durum != "Görevde":
            secilen_personel = None

    program_tablo = []
    gun_tr_list = []
    nobet_gorevleri = []
    rehberlik_siniflari = []

    if secilen_personel:
        dersler = list(
            DersProgrami.objects.aktif().filter(ogretmen=secilen_personel)
            .select_related("sinif_sube", "ders_saati", "ders")
            .order_by("ders_saati__derssaati_no", "sinif_sube__sinif", "sinif_sube__sube")
        )

        # Standart ızgara: sütunlar haftanın tüm iş günleri (Pzt–Cuma; o öğretmenin
        # hafta sonu dersi varsa Cumartesi/Pazar da eklenir), satırlar tanımlı tüm
        # ders saatleri — öğretmenin boş saatleri de "–" olarak görünür.
        dersli_gunler = {d.gun for d in dersler}
        gunler = [
            (db, tr) for i, (db, tr) in enumerate(GUNLER)
            if i < 5 or db in dersli_gunler
        ]
        gun_tr_list = [tr for _, tr in gunler]

        ders_saatleri = {ds.pk: ds for ds in DersSaatleri.objects.all()}
        for d in dersler:
            if d.ders_saati:
                ders_saatleri.setdefault(d.ders_saati.pk, d.ders_saati)

        hucreler = defaultdict(list)
        for d in dersler:
            if d.ders_saati_id:
                hucreler[(d.ders_saati_id, d.gun)].append(d)

        for ds in sorted(ders_saatleri.values(), key=lambda x: x.derssaati_no):
            program_tablo.append({
                "ders_saati": ds.derssaati_no,
                "ders_saati_adi": ds.ders_adi,
                "giris_saat": ds.derssaati_baslangic,
                "cikis_saat": ds.derssaati_bitis,
                "cells": [hucreler.get((ds.pk, gun_db), []) for gun_db, _ in gunler],
            })

        # Nöbet görevleri
        try:
            from nobet.models import NobetGorevi
            nobet_ogretmen = secilen_personel.ogretmen
            nobet_gorevleri = list(
                NobetGorevi.objects.aktif().filter(ogretmen=nobet_ogretmen).order_by("nobet_gun")
            )
        except Exception:
            nobet_gorevleri = []

        # Sınıf rehber öğretmenliği (okul.SinifRehberOgretmeni, aktif yıl)
        from okul.models import SinifRehberOgretmeni
        from okul.utils import get_aktif_egitim_yili

        rehberlik_siniflari = list(
            SinifRehberOgretmeni.objects.filter(
                personel=secilen_personel, egitim_yili=get_aktif_egitim_yili()
            )
            .values_list("sinif_sube__sinif", "sinif_sube__sube")
            .order_by("sinif_sube__sinif", "sinif_sube__sube")
        )

        # Rehberlik hariç haftalık ders saati toplamı
        # .lower() yerine .upper() — Türkçe İ/i karakter sorunu (rehberli̇k != rehberlik)
        ders_saati_toplam = sum(
            1 for d in dersler
            if not (d.ders and "REHBERLİK" in d.ders.ders_adi.upper())
        )

    context = {
        "title": "Haftalık Ders Programı",
        "is_yonetici": yonetici_mi,
        "tum_ogretmenler": tum_ogretmenler,
        "secilen_personel": secilen_personel,
        "secilen_ogretmen_id": str(secilen_personel.pk) if secilen_personel else "",
        "gun_tr_list": gun_tr_list,
        "program_tablo": program_tablo,
        "nobet_gorevleri": nobet_gorevleri,
        "rehberlik_siniflari": rehberlik_siniflari,
        "ders_saati_toplam": ders_saati_toplam if secilen_personel else 0,
        "ders_kaydi_var": any(any(c) for satir in program_tablo for c in satir["cells"]),
    }
    return render(request, "dersprogrami/haftalik_program.html", context)


# ─────────────────────────────────────────────
# Veri Yükleme — Haftalık Ders Programı
# ─────────────────────────────────────────────


@yonetici_required
def rehber_ogretmenler(request):
    """Sınıf rehber öğretmenleri tablosu (okul.SinifRehberOgretmeni).

    Yöneticiler görüntüler; müdür yardımcısı/okul müdürü ders programından gelen
    öneriyi kabul eder, rehberi değiştirir ya da kaldırır.
    """
    from django.shortcuts import get_object_or_404

    from ogrenci.services import rehberlik as rh
    from okul.models import Personel, SinifSube
    from okul.utils import get_aktif_egitim_yili

    egitim_yili = get_aktif_egitim_yili()
    duzenleyebilir = is_ust_yonetici(request.user)

    if request.method == "POST":
        if not duzenleyebilir:
            raise PermissionDenied
        if egitim_yili is None:
            messages.error(request, "Aktif eğitim-öğretim yılı tanımlı değil.")
            return redirect("rehber_ogretmenler")
        islem = request.POST.get("islem")
        if islem == "toplu_kabul":
            sayi = rh.onerileri_toplu_kabul_et(egitim_yili, request.user)
            messages.success(request, f"{sayi} sınıfa ders programındaki rehber öğretmen işlendi.")
        else:
            ss = get_object_or_404(SinifSube, pk=request.POST.get("sinif_sube"))
            if islem == "ata":
                personel = get_object_or_404(Personel.objects.aktif(), pk=request.POST.get("personel"))
                rh.rehber_ata(ss, personel, egitim_yili, request.user)
                messages.success(request, f"{ss} sınıfının rehber öğretmeni: {personel.adi_soyadi}")
            elif islem == "kaldir":
                rh.rehber_kaldir(ss, egitim_yili)
                messages.success(request, f"{ss} sınıfının rehber öğretmeni kaydı kaldırıldı.")
            else:
                messages.error(request, "Geçersiz işlem.")
        return redirect("rehber_ogretmenler")

    satirlar = rh.rehber_tablosu(egitim_yili) if egitim_yili else []
    toplu_kabul_sayisi = sum(
        1 for s in satirlar if s["durum"] == rh.ATANMAMIS and len(s["oneriler"]) == 1
    )
    context = {
        "title": "Sınıf Rehber Öğretmenleri",
        "egitim_yili": egitim_yili,
        "satirlar": satirlar,
        "duzenleyebilir": duzenleyebilir,
        "personeller": Personel.objects.aktif().order_by("adi_soyadi") if duzenleyebilir else [],
        "toplu_kabul_sayisi": toplu_kabul_sayisi,
        "atanmamis_sayisi": sum(1 for s in satirlar if s["kayit"] is None),
    }
    return render(request, "dersprogrami/rehber_ogretmenler.html", context)


# ─────────────────────────────────────────────
# Öğretmen → Ders → Haftalık Saat → Şube Listesi
# ─────────────────────────────────────────────


@yonetici_required
def ogretmen_ders_listesi(request):
    ara = request.GET.get("ara", "").strip()
    ders_filtre = request.GET.get("ders", "").strip()
    brans_filtre = request.GET.get("brans", "").strip()

    qs = (
        DersProgrami.objects.aktif()
        .select_related("ogretmen", "ogretmen__brans", "ders", "sinif_sube")
        .order_by("ogretmen__brans__ad", "ogretmen__adi_soyadi", "ders__ders_adi", "sinif_sube__sinif", "sinif_sube__sube")
    )

    if ara:
        qs = qs.filter(ogretmen__adi_soyadi__icontains=ara)
    if ders_filtre:
        qs = qs.filter(ders__ders_adi__icontains=ders_filtre)
    if brans_filtre:
        qs = qs.filter(ogretmen__brans__ad__iexact=brans_filtre)

    pivot = {}
    for k in qs:
        p = k.ogretmen
        ders_adi = k.ders.ders_adi if k.ders else "—"
        sube_str = str(k.sinif_sube) if k.sinif_sube else "—"
        key = (p.pk, ders_adi)
        if key not in pivot:
            pivot[key] = {"personel": p, "ders_adi": ders_adi, "siniflar": [], "_seen": set(), "haftalik_saat": 0}
        pivot[key]["haftalik_saat"] += 1
        if sube_str not in pivot[key]["_seen"]:
            pivot[key]["_seen"].add(sube_str)
            pivot[key]["siniflar"].append(sube_str)

    ogretmen_gruplari = {}
    for key, row in pivot.items():
        p_pk = key[0]
        if p_pk not in ogretmen_gruplari:
            ogretmen_gruplari[p_pk] = {"personel": row["personel"], "dersler": [], "toplam_saat": 0}
        ogretmen_gruplari[p_pk]["dersler"].append({
            "ders_adi": row["ders_adi"],
            "haftalik_saat": row["haftalik_saat"],
            "siniflar": ", ".join(row["siniflar"]),
        })
        ogretmen_gruplari[p_pk]["toplam_saat"] += row["haftalik_saat"]

    ogretmen_listesi = sorted(
        ogretmen_gruplari.values(),
        key=lambda r: (r["personel"].brans.ad if r["personel"].brans else "", r["personel"].adi_soyadi),
    )

    tum_dersler = sorted({k[1] for k in pivot.keys() if k[1] != "—"})
    tum_branslar = sorted(
        {row["personel"].brans.ad for row in ogretmen_gruplari.values() if row["personel"].brans}
    )

    context = {
        "title": "Öğretmen Ders Listesi",
        "ogretmen_listesi": ogretmen_listesi,
        "ara": ara,
        "ders_filtre": ders_filtre,
        "brans_filtre": brans_filtre,
        "tum_dersler": tum_dersler,
        "tum_branslar": tum_branslar,
    }
    return render(request, "dersprogrami/ogretmen_ders_listesi.html", context)


@ust_yonetici_required
def dersprogrami_yukle(request):
    form = DersProgramiImportForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        from veriaktar.services.ders_programi_import_service import DersProgramiIsleyici

        try:
            f = request.FILES["dosya"]
            tarih = form.cleaned_data["uygulama_tarihi"]
            DersProgramiIsleyici(dosya=f, uygulama_tarihi=tarih).calistir()
            messages.success(request, "Ders programı başarıyla aktarıldı.")
        except Exception as e:
            messages.error(request, f"Hata oluştu: {str(e)}")
        return redirect("dersprogrami_yukle")

    context = {
        "title": "Ders Programı Yükle",
        "form": form,
        "toplam": DersProgrami.objects.aktif().count(),
    }
    return render(request, "dersprogrami/dersprogrami_yukle.html", context)


# ─────────────────────────────────────────────
# FET köprüsü — dışa aktar / sonucu içe al
# ─────────────────────────────────────────────


@ust_yonetici_required
def ogretmen_ders_devri(request):
    """Aktif programda bir öğretmenin derslerini başka bir öğretmene devretme.

    GET: öğretmenler seçilince önizleme (dersler + çakışmalar); POST: seçilen dersleri devret.
    İş mantığı: dersprogrami/services/ogretmen_devri.py."""
    from .services.ogretmen_devri import DersDevriHatasi, devir_onizleme, devri_uygula

    if request.method == "POST":
        form = OgretmenDersDevriForm(request.POST)
        if form.is_valid():
            v = form.cleaned_data
            try:
                sonuc = devri_uygula(
                    v["kaynak"], v["hedef"], request.POST.getlist("dersler"),
                    v["uygulama_tarihi"], kullanici=request.user,
                )
            except DersDevriHatasi as e:
                messages.error(request, str(e))
            else:
                messages.success(
                    request,
                    f"{sonuc['devredilen']} ders {v['kaynak'].adi_soyadi} → {v['hedef'].adi_soyadi} "
                    f"devredildi ({sonuc['uygulama_tarihi']:%d.%m.%Y} itibarıyla"
                    + (", yeni program sürümü aktif yapıldı)." if sonuc["yeni_surum"] else ")."),
                )
                return redirect("ogretmen_ders_devri")
    else:
        form = OgretmenDersDevriForm(request.GET or None)

    onizleme, satirlar = None, []
    if form.is_bound and form.is_valid():
        onizleme = devir_onizleme(form.cleaned_data["kaynak"], form.cleaned_data["hedef"])
        # Hata sonrası yeniden gösterimde kullanıcının seçimini koru (ilk açılışta hepsi seçili)
        secili = (
            {int(i) for i in request.POST.getlist("dersler") if i.isdigit()}
            if request.method == "POST" else None
        )
        for d in onizleme.dersler:
            cakisma = onizleme.cakismalar.get(d.pk)
            satirlar.append({
                "ders": d,
                "cakisma": cakisma,
                "secili": not cakisma and (secili is None or d.pk in secili),
            })

    return render(request, "dersprogrami/ogretmen_ders_devri.html", {
        "title": "Öğretmen Ders Devri",
        "form": form,
        "onizleme": onizleme,
        "satirlar": satirlar,
        "yerinde": bool(
            onizleme and onizleme.aktif_tarih
            and form.cleaned_data["uygulama_tarihi"] == onizleme.aktif_tarih
        ),
    })


@ust_yonetici_required
def fet_kopru(request):
    from okul.models import VeriAktarimGecmisi
    from okul.utils import get_aktif_dp_tarihi

    from .services.fet_kopru import FetKopruHatasi, fet_iceri_aktar

    form = FetSonucYukleForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            sonuc = fet_iceri_aktar(
                request.FILES["dosya"], form.cleaned_data["uygulama_tarihi"], kullanici=request.user
            )
        except FetKopruHatasi as e:
            messages.error(request, str(e))
        else:
            messages.success(
                request,
                f"FET sonucundan {sonuc['eklenen']} ders kaydı "
                f"{sonuc['uygulama_tarihi']:%d.%m.%Y} tarihli yeni program olarak içe aktarıldı. "
                "Gözden geçirip aşağıdan aktif yapabilirsiniz.",
            )
            for uyari in sonuc["uyarilar"]:
                messages.warning(request, uyari)
            return redirect("fet_kopru")

    surumler = (
        DersProgrami.objects.filter(arsivlendi=False)
        .values("uygulama_tarihi")
        .annotate(adet=Count("id"))
        .order_by("-uygulama_tarihi")
    )
    fet_tarihleri = set(
        VeriAktarimGecmisi.objects.filter(
            dosya_turu="ders_programi", notlar__startswith="FET'ten"
        ).values_list("uygulama_tarihi", flat=True)
    )
    context = {
        "title": "FET Köprüsü",
        "form": form,
        "paket_form": FetPaketYukleForm(),
        "gelenler": FetYayini.objects.defer("fet_icerik").select_related("isleyen")[:20],
        "aktif_tarih": get_aktif_dp_tarihi(),
        "aktif_adet": DersProgrami.objects.aktif().count(),
        "surumler": [dict(s, fet=s["uygulama_tarihi"] in fet_tarihleri) for s in surumler],
    }
    return render(request, "dersprogrami/fet_kopru.html", context)


@ust_yonetici_required
def fet_indir(request):
    from django.http import HttpResponse

    from okul.models import OkulBilgi
    from okul.utils import get_aktif_dp_tarihi

    from .services.fet_kopru import FetKopruHatasi, fet_disa_aktar

    okul = OkulBilgi.objects.first()
    try:
        icerik = fet_disa_aktar(kurum_adi=okul.okul_adi if okul else "")
    except FetKopruHatasi as e:
        messages.error(request, str(e))
        return redirect("fet_kopru")

    tarih = get_aktif_dp_tarihi()
    dosya_adi = f"ders_programi_{tarih:%Y%m%d}.fet" if tarih else "ders_programi.fet"
    response = HttpResponse(icerik, content_type="application/xml; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{dosya_adi}"'
    return response


@ust_yonetici_required
def fet_aktif_yap(request):
    from .services.fet_kopru import FetKopruHatasi, programi_aktif_yap

    if request.method != "POST":
        return redirect("fet_kopru")
    try:
        tarih = datetime.strptime(request.POST.get("uygulama_tarihi", ""), "%Y-%m-%d").date()
        programi_aktif_yap(tarih)
    except ValueError:
        messages.error(request, "Geçersiz tarih.")
    except FetKopruHatasi as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"{tarih:%d.%m.%Y} tarihli ders programı artık aktif.")
    return redirect("fet_kopru")


# ─────────────────────────────────────────────
# FET bilgisayarından gelen paketler (gelen kutusu)
# bkz. dersprogrami/services/fet_yayin.py
# ─────────────────────────────────────────────


def _istek_anahtari(request):
    yetki = request.headers.get("Authorization", "")
    if yetki.startswith("Bearer "):
        return yetki[7:].strip()
    return request.headers.get("X-Fet-Yayin-Anahtari", "")


@csrf_exempt
def fet_yayin_al(request):
    """FET bilgisayarının paket gönderdiği adres (oturum değil, ortak anahtar ister)."""
    from django.conf import settings
    from django.http import JsonResponse

    from .services.fet_yayin import FetYayinHatasi, anahtar_dogru_mu, paket_kaydet

    if request.method != "POST":
        return JsonResponse({"hata": "Yalnızca POST."}, status=405)
    if not getattr(settings, "FET_YAYIN_ANAHTARI", ""):
        return JsonResponse({"hata": "Sunucuda FET_YAYIN_ANAHTARI tanımlı değil."}, status=503)
    if not anahtar_dogru_mu(_istek_anahtari(request)):
        return JsonResponse({"hata": "Anahtar geçersiz."}, status=403)
    dosya = request.FILES.get("paket")
    if dosya is None:
        return JsonResponse({"hata": "'paket' alanında zip dosyası bekleniyor."}, status=400)
    try:
        yayin, yeni = paket_kaydet(dosya.read())
    except FetYayinHatasi as e:
        return JsonResponse({"hata": str(e)}, status=400)
    return JsonResponse({
        "id": yayin.pk, "yeni": yeni, "durum": yayin.durum,
        "uygulama_tarihi": yayin.uygulama_tarihi.isoformat(), "ozet": yayin.ozet,
    }, status=201 if yeni else 200)


@ust_yonetici_required
def fet_paket_yukle(request):
    from .services.fet_yayin import FetYayinHatasi, paket_kaydet

    form = FetPaketYukleForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            yayin, yeni = paket_kaydet(request.FILES["paket"].read())
        except FetYayinHatasi as e:
            messages.error(request, str(e))
        else:
            if not yeni:
                messages.info(request, "Bu paket daha önce gelmiş; mevcut kayıt açıldı.")
            return redirect("fet_gelen_detay", pk=yayin.pk)
    return redirect("fet_kopru")


def _yayin(pk):
    from django.shortcuts import get_object_or_404

    return get_object_or_404(FetYayini, pk=pk)


@ust_yonetici_required
def fet_gelen_detay(request, pk):
    from okul.utils import get_aktif_dp_tarihi

    from .services.fet_yayin import on_kontrol

    yayin = _yayin(pk)
    kontrol = on_kontrol(yayin) if yayin.durum == FetYayini.DURUM_BEKLIYOR else None
    gunler = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma"]
    nobet_gunleri = [(g, sorted((n for n in yayin.nobet if n["gun"] == g), key=lambda n: (n["yer"], n["ogretmen"])))
                     for g in gunler]
    return render(request, "dersprogrami/fet_gelen_detay.html", {
        "title": "Gelen FET Programı",
        "yayin": yayin,
        "kontrol": kontrol,
        "nobet_gunleri": nobet_gunleri,
        "aktif_tarih": get_aktif_dp_tarihi(),
    })


@ust_yonetici_required
def fet_gelen_islem(request, pk, islem):
    from .services.fet_yayin import FetYayinHatasi, aktif_yap, ice_al, reddet

    if request.method != "POST":
        return redirect("fet_gelen_detay", pk=pk)
    yayin = _yayin(pk)
    try:
        if islem in ("ice-al", "uzerine-yaz"):
            sonuc = ice_al(yayin, kullanici=request.user, uzerine_yaz=(islem == "uzerine-yaz"))
            if sonuc["silinen"]:
                messages.warning(request, f"Aynı tarihli eski kayıtlar silindi: {sonuc['silinen']['ders']} ders kaydı, "
                                          f"{sonuc['silinen']['nobet']} nöbet görevi.")
            messages.success(request, f"{yayin.uygulama_tarihi:%d.%m.%Y} tarihli yeni sürüm olarak içeri alındı: "
                                      f"{sonuc['ders']} ders kaydı, {sonuc['nobet']} nöbet görevi. "
                                      "Gözden geçirip aktif yapabilirsiniz.")
            for u in sonuc["uyarilar"]:
                messages.warning(request, u)
        elif islem == "aktif-yap":
            aktif_yap(yayin)
            messages.success(request, f"{yayin.uygulama_tarihi:%d.%m.%Y} tarihli ders programı ve nöbet listesi "
                                      "artık aktif.")
        elif islem == "reddet":
            reddet(yayin, kullanici=request.user)
            messages.info(request, "Paket reddedildi; hiçbir veri değişmedi.")
    except FetYayinHatasi as e:
        messages.error(request, str(e))
    return redirect("fet_gelen_detay", pk=pk)
