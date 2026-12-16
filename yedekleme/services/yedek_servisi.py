"""Veritabanı VE medya (`media/`) yedeklerini oluşturma, listeleme, indirme,
yükleme, silme ve geri yükleme servisleri.

`backups/` dizinindeki `*.dump` dosyaları tek kaynak kabul edilir — ayrı bir Django
modeli tutulmaz; böylece `deploy.sh`'in otomatik aldığı yedekler de bu listede
görünür. CLAUDE.md'de belirtildiği gibi bu dosyalar gerçek veritabanı yedekleridir.
Medya yedekleri (`media_*.tar.gz`) de aynı dizinde, adlarındaki `media_` önekiyle
`.dump` dosyalarından ayrılarak tutulur — sunucu değişimi (yeni bir sunucuya taşıma)
sırasında veritabanının yanında `media/` içindeki öğrenci/personel dosyalarının da
kaybolmaması içindir (bkz. görüşme notları).

Başka bir ortamdan (örn. başka bir okul sunucusundan) elle indirilmiş bir `.dump`
dosyası, web arayüzündeki "Yedek Yükle" formuyla `backups/` dizinine kopyalanıp
mevcut geri yükleme akışına (`yedek_geri_yukle_onay` → `yedek_geri_yukle`) dahil
edilebilir — bkz. `yedek_yukle()`. Aynısı medya yedekleri için `medya_yedek_yukle()`
ile geçerlidir.

Bu modül `pg_dump`/`pg_restore`'u DAİMA host'ta kurulu ikili dosyalarla, TCP
üzerinden (`.env`'deki DB_HOST/DB_PORT) çalıştırır — PostgreSQL bir Podman/Docker
konteynerinde çalışıyor olsa bile: konteyner `127.0.0.1:<port>`'a açık olduğundan
(bkz. `kurulumcu/veritabani.py`) bu her zaman yeterlidir. Bilinçli bir tercihtir:
bu servis web isteği içinden, sunucunun servis kullanıcısı olarak (bkz.
`kurulumcu/servis_kullanicisi.py`) çalışır ve bu kullanıcıya kesinlikle podman/docker
erişimi VERİLMEZ — konteyner içine `exec` ile girme (rootless Podman'da zaten yalnızca
konteyneri oluşturan OS kullanıcısı için mümkündür) burada hiç kullanılmaz. `deploy.sh`
(`senolirmak` olarak çalışır) kendi pre-deploy güvenlik yedeği için de aynı yaklaşımı
(host'taki pg_dump, TCP) kullanır — ikisi ayrı süreçlerdir ama artık ikisi de
`backups/`'a (paylaşılan, setgid'li dizin — bkz. `kurulumcu/servis_kullanicisi.py:
paylasilan_yedek_dizinini_hazirla`) aynı şekilde yazar.

Medya yedeği ayrıca `media/` dışındaki tahta deposu dosyalarını da taşır
(`SISTEM_ONEKI` altında): tahtaların APT deposu imza anahtarı ve tahtalara
sunulmuş paket arşivi (`tahta-deposu/`, servis kullanıcısına ait) — bkz.
`tahtalar/services/depo_anahtari.py`, `apt_deposu.py`.
Bunlar geri yüklemede `media/`'ye DEĞİL asıl yerlerine yazılır: `media/` nginx
tarafından herkese sunulur, özel anahtar oraya asla açılmamalıdır.

Medya yedekleme/geri yükleme ise (pg_dump/restore'un aksine) hiçbir harici araca ya
da ayrıcalığa ihtiyaç duymaz: sunucu kullanıcısı (`akalsite`) zaten `media/`'nin
sahibidir (bkz. `kurulumcu/servis_kullanicisi.py: calisma_zamani_dosyalarini_devret`),
bu yüzden saf Python `tarfile`/`shutil` ile çalışır.

Tüm view'lar bu modülü çağırmadan önce yetki kontrolünü (mudur_yardimcisi_required)
yapmış olmalıdır — burada ek bir yetki kontrolü yoktur.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.db import connection

BACKUP_DIR: Path = settings.BASE_DIR / "backups"
MEDIA_DIR: Path = Path(settings.MEDIA_ROOT)
ZAMAN_ASIMI_SANIYE = 600  # pg_dump/pg_restore için üst sınır
RAPOR_ZAMAN_ASIMI_SANIYE = 120  # yalnızca arşiv okuyan (DB'ye bağlanmayan) rapor çağrıları için
PG_DUMP_IMZASI = b"PGDMP"  # pg_dump -Fc (custom format) dosyalarının baştaki imzası
GZIP_IMZASI = b"\x1f\x8b"  # gzip (dolayısıyla .tar.gz) dosyalarının baştaki imzası
MEDYA_YEDEK_ONEKI = "media_"
MEDYA_YEDEK_UZANTISI = ".tar.gz"
# Medya arşivinde `media/` dışındaki sistem dosyalarının öneki — bkz. modül docstring'i.
SISTEM_ONEKI = "_akalyonetim_sistem"
_TAHTA_ANAHTARI = f"{SISTEM_ONEKI}/tahta-apt-imza-anahtari.json"
_TAHTA_PAKETLERI = f"{SISTEM_ONEKI}/tahta-paketleri"

log = logging.getLogger(__name__)


class YedekHatasi(Exception):
    """Yedekleme/geri yükleme sırasında oluşan, kullanıcıya gösterilebilir hatalar için."""


@dataclass
class YedekDosyasi:
    ad: str
    boyut_mb: float
    olusturma_tarihi: datetime


@dataclass
class MedyaArsivBilgisi:
    dosya_sayisi: int
    toplam_boyut_mb: float
    tahta_anahtari: bool = False
    tahta_paket_sayisi: int = 0


@dataclass
class TabloFarki:
    tablo: str
    canli: int
    yedek: int

    @property
    def fark(self) -> int:
        return self.yedek - self.canli


@dataclass
class YedekRaporu:
    olusturma_tarihi: str
    kaynak_db: str
    kaynak_db_eslesiyor: bool
    toplam_tablo: int
    ayni_tablo_sayisi: int
    okul_adi: str | None = None
    aktif_egitim_yili: str | None = None
    farkli_tablolar: list[TabloFarki] = field(default_factory=list)


def _db_ayarlari() -> dict[str, str]:
    db = settings.DATABASES["default"]
    return {
        "ad": db["NAME"],
        "kullanici": db["USER"],
        "sifre": db["PASSWORD"] or "",
        "host": db["HOST"] or "localhost",
        "port": str(db["PORT"] or "5432"),
    }


def _komut_hazirla(temel_komut: list[str]) -> list[str]:
    """Sandbox'lanmış geliştirme ortamlarında host'a çıkmak için gerekebilecek bir
    komut önekini (örn. 'flatpak-spawn --host') .env'den okuyup öne ekler. Podman/docker
    ile ilgisizdir — yalnızca pg_dump/pg_restore ikili dosyalarının sandbox dışına
    çıkılmadan görünmediği geliştirme ortamları içindir."""
    onek = os.getenv("YEDEKLEME_KOMUT_ONEKI", "").strip()
    if not onek:
        return temel_komut
    return [*shlex.split(onek), *temel_komut]


def _arac_bulunamadi_mesaji() -> str:
    return (
        "'pg_dump'/'pg_restore' bulunamadı. PostgreSQL istemci araçlarının host'ta kurulu "
        "olduğundan emin olun (örn. 'sudo apt install postgresql-client' ya da "
        "'sudo dnf install postgresql') — PostgreSQL bir konteynerde çalışıyor olsa bile bu "
        "araçlar TCP üzerinden (127.0.0.1) bağlanır, konteyner içine girmez."
    )


def _pg_restore_arac_komutu() -> list[str]:
    """`pg_restore`'u doğrudan (host'ta kurulu ikili dosyayla) çalıştıracak komutu
    hazırlar.

    Yalnızca arşiv dosyasını okuyan çağrılar (`-l`, `--data-only -f -`) için
    yeterlidir — bu çağrılar hiçbir veritabanına bağlanmaz, dolayısıyla
    `yedek_geri_yukle()`'in aksine -U/-h/-d veya PGPASSWORD gerekmez.
    """
    return _komut_hazirla(["pg_restore"])


def guvenli_yol(dosya_adi: str) -> Path:
    """Dosya adını yalnızca backups/ içindeki gerçek bir .dump dosyasına çözer;
    path traversal veya dizin dışına çıkma girişimlerini reddeder."""
    ad = Path(dosya_adi).name  # herhangi bir dizin bileşenini at (../ dahil)
    if not ad.endswith(".dump"):
        raise YedekHatasi("Geçersiz dosya adı.")
    yol = (BACKUP_DIR / ad).resolve()
    if yol.parent != BACKUP_DIR.resolve() or not yol.is_file():
        raise YedekHatasi("Yedek dosyası bulunamadı.")
    return yol


def yedekleri_listele() -> list[YedekDosyasi]:
    BACKUP_DIR.mkdir(exist_ok=True)
    sonuc = []
    for yol in BACKUP_DIR.glob("*.dump"):
        istat = yol.stat()
        sonuc.append(
            YedekDosyasi(
                ad=yol.name,
                boyut_mb=round(istat.st_size / (1024 * 1024), 2),
                olusturma_tarihi=datetime.fromtimestamp(istat.st_mtime),
            )
        )
    return sorted(sonuc, key=lambda y: y.olusturma_tarihi, reverse=True)


def _pg_dump_calistir(hedef: Path, ayar: dict[str, str]) -> None:
    """pg_dump'ı host'ta kurulu ikili dosyayla, TCP + PGPASSWORD üzerinden çalıştırıp
    çıktısını (stdout) hedef dosyaya yazar (bkz. modül docstring'i — podman/docker
    exec kasıtlı olarak kullanılmaz)."""
    komut = _komut_hazirla(
        [
            "pg_dump", "-h", ayar["host"], "-p", ayar["port"],
            "-U", ayar["kullanici"], "-d", ayar["ad"], "-Fc",
        ]
    )
    ortam = {**os.environ, "PGPASSWORD": ayar["sifre"]}

    try:
        with open(hedef, "wb") as f:
            sonuc = subprocess.run(
                komut, stdout=f, stderr=subprocess.PIPE, env=ortam, timeout=ZAMAN_ASIMI_SANIYE
            )
    except subprocess.TimeoutExpired as exc:
        raise YedekHatasi(
            f"Yedekleme {ZAMAN_ASIMI_SANIYE} saniyede tamamlanamadı (zaman aşımı)."
        ) from exc
    except FileNotFoundError as exc:
        raise YedekHatasi(_arac_bulunamadi_mesaji()) from exc
    except PermissionError as exc:
        raise YedekHatasi(f"'{hedef}' dosyasına yazma izni yok (dosya/dizin izinlerini kontrol edin).") from exc

    if sonuc.returncode != 0:
        hata_metni = sonuc.stderr.decode(errors="replace").strip()
        raise YedekHatasi(f"Yedekleme başarısız oldu: {hata_metni or 'bilinmeyen hata'}")


def yedek_olustur(etiket: str = "web") -> Path:
    """pg_dump ile yeni bir yedek oluşturur ve dosya yolunu döner."""
    BACKUP_DIR.mkdir(exist_ok=True)
    ayar = _db_ayarlari()
    zaman = datetime.now().strftime("%Y%m%d_%H%M%S")
    hedef = BACKUP_DIR / f"{ayar['ad']}_{etiket}_{zaman}.dump"

    try:
        _pg_dump_calistir(hedef, ayar)
    except YedekHatasi:
        hedef.unlink(missing_ok=True)
        raise

    if not hedef.exists() or hedef.stat().st_size == 0:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi("Yedekleme başarısız oldu: çıktı dosyası boş.")

    return hedef


def yedek_yukle(dosya) -> Path:
    """Kullanıcının web formundan yüklediği bir dump dosyasını `backups/` içine
    kaydeder (bkz. `yedekleme/forms.py: YedekYuklemeForm`).

    Hedef dosya adı yüklenen dosyanın orijinal adından değil, biz tarafımızdan
    üretilir (path traversal / çakışma riskini ortadan kaldırmak için); dosyanın
    gerçekten bir pg_dump custom-format çıktısı olduğu baştaki `PGDMP` imzasıyla
    doğrulanır — uzantı kontrolü tek başına yeterli değildir.
    """
    ilk_baytlar = dosya.read(len(PG_DUMP_IMZASI))
    dosya.seek(0)
    if ilk_baytlar != PG_DUMP_IMZASI:
        raise YedekHatasi(
            "Geçersiz dosya: bir PostgreSQL 'custom format' (pg_dump -Fc) yedeği değil."
        )

    BACKUP_DIR.mkdir(exist_ok=True)
    ayar = _db_ayarlari()
    zaman = datetime.now().strftime("%Y%m%d_%H%M%S")
    hedef = BACKUP_DIR / f"{ayar['ad']}_disaridan_{zaman}.dump"

    try:
        with open(hedef, "wb") as f:
            for parca in dosya.chunks():
                f.write(parca)
    except OSError as exc:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi(f"Dosya kaydedilemedi: {exc}") from exc

    if hedef.stat().st_size == 0:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi("Yüklenen dosya boş.")

    return hedef


def yedek_bilgisi(yol: Path) -> dict[str, str]:
    """Yedek dosyasının başlığından (TOC) alınma tarihini ve kaynak veritabanı
    adını okur — `pg_restore -l`, arşivi hiçbir veritabanına geri yüklemeden
    yalnızca içeriğini listeler."""
    komut = [*_pg_restore_arac_komutu(), "-l"]

    try:
        with open(yol, "rb") as f:
            sonuc = subprocess.run(
                komut, stdin=f, capture_output=True, timeout=RAPOR_ZAMAN_ASIMI_SANIYE
            )
    except subprocess.TimeoutExpired as exc:
        raise YedekHatasi("Yedek başlığı okunamadı (zaman aşımı).") from exc
    except FileNotFoundError as exc:
        raise YedekHatasi(_arac_bulunamadi_mesaji()) from exc
    except PermissionError as exc:
        raise YedekHatasi(f"'{yol.name}' dosyasına okuma izni yok (dosya izinlerini kontrol edin).") from exc

    if sonuc.returncode != 0:
        hata_metni = sonuc.stderr.decode(errors="replace").strip()
        raise YedekHatasi(f"Yedek dosyası okunamadı: {hata_metni or 'bozuk ya da geçersiz dosya'}")

    baslik = sonuc.stdout.decode(errors="replace")
    tarih = re.search(r"Archive created at (.+)", baslik)
    dbadi = re.search(r"dbname:\s*(.+)", baslik)
    return {
        "olusturma_tarihi": tarih.group(1).strip() if tarih else "bilinmiyor",
        "kaynak_db": dbadi.group(1).strip() if dbadi else "bilinmiyor",
    }


_COPY_BASLIK = re.compile(r"^COPY public\.([A-Za-z0-9_]+) \(([^)]*)\) FROM stdin;$")

# Yedek raporunda satır sayısının ötesinde gerçek içeriği de gösterilecek tablolar
# — okul adı ve aktif eğitim-öğretim yılı bu ikisinden okunur (bkz. CLAUDE.md
# "Aktif eğitim-öğretim yılı ve aktif tarih kavramı").
_OZET_TABLOLARI = frozenset({"okul_bilgi", "egitim_ogretim_yili"})


def _pg_restore_veri_metni(yol: Path) -> str:
    """`pg_restore --data-only -f -` çıktısını (düz SQL metni) döner; hiçbir
    veritabanına bağlanmaz/yazmaz, yalnızca arşivi okur.

    Çıktı tamamen belleğe alınır; okul ölçeğindeki veri setleri için sorun
    değildir, çok büyük veritabanlarında (birkaç GB'ı aşan) bellek kullanımı
    artabilir.
    """
    komut = [*_pg_restore_arac_komutu(), "--data-only", "-f", "-"]

    try:
        with open(yol, "rb") as f:
            sonuc = subprocess.run(
                komut, stdin=f, capture_output=True, timeout=ZAMAN_ASIMI_SANIYE
            )
    except subprocess.TimeoutExpired as exc:
        raise YedekHatasi("Yedek verisi okunamadı (zaman aşımı).") from exc
    except FileNotFoundError as exc:
        raise YedekHatasi(_arac_bulunamadi_mesaji()) from exc
    except PermissionError as exc:
        raise YedekHatasi(f"'{yol.name}' dosyasına okuma izni yok (dosya izinlerini kontrol edin).") from exc

    if sonuc.returncode != 0:
        hata_metni = sonuc.stderr.decode(errors="replace").strip()
        raise YedekHatasi(f"Yedek verisi okunamadı: {hata_metni or 'bozuk ya da geçersiz dosya'}")

    return sonuc.stdout.decode(errors="replace")


def yedek_tablo_sayimlari(yol: Path) -> dict[str, int]:
    """Yedek dosyasını geri yüklemeden, içindeki her tablonun kaç satır veri
    taşıdığını döner (bkz. `_copy_bloklarini_ayristir`)."""
    sayimlar, _ = _copy_bloklarini_ayristir(_pg_restore_veri_metni(yol))
    return sayimlar


def _copy_alan_coz(ham: str) -> str:
    """PostgreSQL COPY TEXT formatındaki temel kaçış dizilerini çözer (tab, yeni
    satır, ters taksim); okul adı/eğitim yılı gibi düz metin alanları için
    yeterlidir — sekizlik kaçışlar (\\ddd) gibi nadir durumlar çözülmez."""
    return (
        ham.replace("\\t", "\t")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\\\", "\\")
    )


def _copy_bloklarini_ayristir(
    metin: str, detay_tablolari: frozenset[str] = frozenset()
) -> tuple[dict[str, int], dict[str, list[dict[str, str | None]]]]:
    """`pg_restore --data-only -f -` çıktısını tek geçişte ayrıştırır.

    Her tablo bir `COPY public.<tablo> (kolon1, kolon2, ...) FROM stdin;`
    satırıyla başlar ve tek başına `\\.` satırıyla biter. Her tablo için satır
    sayısı döner; `detay_tablolari`'nda adı geçen (genelde küçük, tekil kayıtlı)
    tablolar için ayrıca sütun adı → değer sözlükleri de döner. Hiçbir
    veritabanına bağlanılmaz.
    """
    sayimlar: dict[str, int] = {}
    detaylar: dict[str, list[dict[str, str | None]]] = {}
    tablo: str | None = None
    kolonlar: list[str] = []
    detay_aliniyor = False

    for satir in metin.splitlines():
        if tablo is None:
            eslesme = _COPY_BASLIK.match(satir)
            if eslesme:
                tablo = eslesme.group(1)
                sayimlar[tablo] = 0
                detay_aliniyor = tablo in detay_tablolari
                if detay_aliniyor:
                    kolonlar = [k.strip() for k in eslesme.group(2).split(",")]
                    detaylar[tablo] = []
            continue
        if satir == "\\.":
            tablo = None
            continue
        sayimlar[tablo] += 1
        if detay_aliniyor:
            degerler = satir.split("\t")
            detaylar[tablo].append(
                {
                    kolon: (None if deger == "\\N" else _copy_alan_coz(deger))
                    for kolon, deger in zip(kolonlar, degerler, strict=False)
                }
            )
    return sayimlar, detaylar


def _copy_bloklarini_say(metin: str) -> dict[str, int]:
    sayimlar, _ = _copy_bloklarini_ayristir(metin)
    return sayimlar


def _okul_ozetini_cikar(
    detaylar: dict[str, list[dict[str, str | None]]],
) -> tuple[str | None, str | None]:
    """`okul_bilgi` (tekil kayıt) ve `egitim_ogretim_yili` COPY verilerinden okul
    adını ve `okul_bilgi.okul_egtyil_id`'nin işaret ettiği aktif eğitim-öğretim
    yılını çıkarır. Yedekte bu tablolar yoksa ya da aktif yıl seçilmemişse
    (`okul_egtyil_id` NULL) ilgili değer(ler) None döner."""
    okul_satirlari = detaylar.get("okul_bilgi") or []
    if not okul_satirlari:
        return None, None

    okul = okul_satirlari[0]
    okul_adi = okul.get("okul_adi") or None

    yil_id = okul.get("okul_egtyil_id")
    aktif_yil = None
    if yil_id:
        for satir in detaylar.get("egitim_ogretim_yili") or []:
            if satir.get("id") == yil_id:
                aktif_yil = satir.get("egitim_yili")
                break
    return okul_adi, aktif_yil


def mevcut_db_tablo_sayimlari(tablolar: Iterable[str]) -> dict[str, int]:
    """Verilen tablo adları için mevcut (canlı, Django'nun bağlı olduğu) veritabanındaki
    satır sayılarını döner; tablo mevcut şemada yoksa sonuçta yer almaz (örn. yedek
    farklı bir migration setiyle alınmışsa)."""
    mevcut_tablolar = set(connection.introspection.table_names())
    sayimlar: dict[str, int] = {}
    with connection.cursor() as imlec:
        for tablo in tablolar:
            if tablo not in mevcut_tablolar:
                continue
            # `tablo`, yalnızca [A-Za-z0-9_] karakterlerine izin veren _COPY_SATIRI
            # regex'inden geldiği için doğrudan gömülmesi güvenlidir.
            imlec.execute(f'SELECT COUNT(*) FROM "{tablo}"')
            sayimlar[tablo] = imlec.fetchone()[0]
    return sayimlar


def yedek_raporu(yol: Path) -> YedekRaporu:
    """Bir yedeği geri yüklemeden önce özetler: ne zaman alındığı, hangi
    veritabanından alındığı ve mevcut (canlı) veritabanıyla arasındaki tablo
    bazlı satır sayısı farkları. `yedek_geri_yukle_onay` ekranında kullanıcıya
    gösterilir; hiçbir veriyi değiştirmez."""
    bilgi = yedek_bilgisi(yol)
    yedek_sayimlari, ozet_detaylari = _copy_bloklarini_ayristir(
        _pg_restore_veri_metni(yol), detay_tablolari=_OZET_TABLOLARI
    )
    canli_sayimlari = mevcut_db_tablo_sayimlari(yedek_sayimlari.keys())

    tum_tablolar = sorted(set(yedek_sayimlari) | set(canli_sayimlari))
    farklilar = []
    ayni = 0
    for tablo in tum_tablolar:
        canli = canli_sayimlari.get(tablo, 0)
        yedekteki = yedek_sayimlari.get(tablo, 0)
        if canli == yedekteki:
            ayni += 1
        else:
            farklilar.append(TabloFarki(tablo=tablo, canli=canli, yedek=yedekteki))

    okul_adi, aktif_egitim_yili = _okul_ozetini_cikar(ozet_detaylari)

    ayar = _db_ayarlari()
    return YedekRaporu(
        olusturma_tarihi=bilgi["olusturma_tarihi"],
        kaynak_db=bilgi["kaynak_db"],
        kaynak_db_eslesiyor=(bilgi["kaynak_db"] == ayar["ad"]),
        toplam_tablo=len(tum_tablolar),
        ayni_tablo_sayisi=ayni,
        okul_adi=okul_adi,
        aktif_egitim_yili=aktif_egitim_yili,
        farkli_tablolar=sorted(farklilar, key=lambda t: abs(t.fark), reverse=True),
    )


def yedek_sil(dosya_adi: str) -> None:
    yol = guvenli_yol(dosya_adi)
    yol.unlink()


def yedek_geri_yukle(dosya_adi: str) -> None:
    """Seçilen yedeği geri yükler.

    Çağıran view, geri yükleme öncesi doğrulama metnini (DB adı) kontrol etmiş ve
    ayrıca bir güvenlik yedeği (yedek_olustur) almış olmalıdır — bu fonksiyon
    yalnızca fiziksel pg_restore işlemini yapar, ek bir onay/güvenlik adımı içermez.
    """
    yol = guvenli_yol(dosya_adi)
    ayar = _db_ayarlari()

    # --no-owner/--no-privileges: yedek başka bir DB rolüyle (örn. üretimdeki
    # kullanıcıyla) alınmış olabilir; o rol bu sunucuda yoksa her tablo için
    # "role ... does not exist" hatası çıkar. Nesneler geri yüklemeyi yapan
    # kullanıcıya ait olur — uygulama zaten bu kullanıcıyla bağlanır.
    komut = _komut_hazirla(
        [
            "pg_restore", "-h", ayar["host"], "-p", ayar["port"],
            "-U", ayar["kullanici"], "-d", ayar["ad"], "--clean", "--if-exists",
            "--no-owner", "--no-privileges",
        ]
    )
    ortam = {**os.environ, "PGPASSWORD": ayar["sifre"]}

    try:
        with open(yol, "rb") as f:
            sonuc = subprocess.run(
                komut, stdin=f, stderr=subprocess.PIPE, env=ortam, timeout=ZAMAN_ASIMI_SANIYE
            )
    except subprocess.TimeoutExpired as exc:
        raise YedekHatasi(
            f"Geri yükleme {ZAMAN_ASIMI_SANIYE} saniyede tamamlanamadı (zaman aşımı)."
        ) from exc
    except FileNotFoundError as exc:
        raise YedekHatasi(_arac_bulunamadi_mesaji()) from exc
    except PermissionError as exc:
        raise YedekHatasi(f"'{yol.name}' dosyasına okuma izni yok (dosya izinlerini kontrol edin).") from exc

    # pg_restore, --clean ile var olmayan nesneler için zararsız uyarılar da
    # basabilir; yine de dönüş kodu != 0 olduğunda işlemi başarısız kabul ediyoruz.
    if sonuc.returncode != 0:
        hata_metni = sonuc.stderr.decode(errors="replace").strip()
        raise YedekHatasi(f"Geri yükleme hata(lar)la tamamlandı: {hata_metni[-2000:]}")


# ---------------------------------------------------------------------------
# Medya (`media/`) yedekleri — bkz. modül docstring'i
# ---------------------------------------------------------------------------

def medya_guvenli_yol(dosya_adi: str) -> Path:
    """Dosya adını yalnızca backups/ içindeki gerçek bir medya arşivine
    (`media_*.tar.gz`) çözer; path traversal veya dizin dışına çıkma girişimlerini
    reddeder. `.dump` dosyalarıyla aynı dizini paylaştığından hem önek hem uzantı
    kontrol edilir (bkz. `guvenli_yol`)."""
    ad = Path(dosya_adi).name  # herhangi bir dizin bileşenini at (../ dahil)
    if not (ad.startswith(MEDYA_YEDEK_ONEKI) and ad.endswith(MEDYA_YEDEK_UZANTISI)):
        raise YedekHatasi("Geçersiz dosya adı.")
    yol = (BACKUP_DIR / ad).resolve()
    if yol.parent != BACKUP_DIR.resolve() or not yol.is_file():
        raise YedekHatasi("Medya yedeği bulunamadı.")
    return yol


def medya_yedekleri_listele() -> list[YedekDosyasi]:
    BACKUP_DIR.mkdir(exist_ok=True)
    sonuc = []
    for yol in BACKUP_DIR.glob(f"{MEDYA_YEDEK_ONEKI}*{MEDYA_YEDEK_UZANTISI}"):
        istat = yol.stat()
        sonuc.append(
            YedekDosyasi(
                ad=yol.name,
                boyut_mb=round(istat.st_size / (1024 * 1024), 2),
                olusturma_tarihi=datetime.fromtimestamp(istat.st_mtime),
            )
        )
    return sorted(sonuc, key=lambda y: y.olusturma_tarihi, reverse=True)


def medya_yedek_olustur(etiket: str = "web") -> Path:
    """`media/`'nin tamamını `backups/` altına `.tar.gz` olarak arşivler ve dosya
    yolunu döner.

    pg_dump'ın aksine harici bir araca ya da TCP bağlantısına ihtiyaç duymaz —
    `akalsite` zaten `media/`'nin sahibi olduğundan saf Python `tarfile` yeterlidir.
    Arşivdeki yollar `media/` önekini İÇERMEZ (`media/ogrenci/x.pdf` değil
    `ogrenci/x.pdf`) — böylece geri yüklerken doğrudan `MEDIA_DIR` içine açılabilir.

    Okul ölçeğindeki veri setleri için yeterlidir; çok büyük `media/` dizinlerinde
    (birkaç GB'ı aşan) bu senkron işlem uzun sürebilir ve web sunucusunun/ters
    proxy'nin istek zaman aşımına takılabilir."""
    BACKUP_DIR.mkdir(exist_ok=True)
    MEDIA_DIR.mkdir(exist_ok=True)
    zaman = datetime.now().strftime("%Y%m%d_%H%M%S")
    hedef = BACKUP_DIR / f"{MEDYA_YEDEK_ONEKI}{etiket}_{zaman}{MEDYA_YEDEK_UZANTISI}"

    try:
        with tarfile.open(hedef, "w:gz") as tf:
            for oge in MEDIA_DIR.iterdir():
                if oge.name == SISTEM_ONEKI:
                    continue
                tf.add(oge, arcname=oge.name)
            _sistem_dosyalarini_ekle(tf)
    except OSError as exc:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi(f"Medya yedeği oluşturulamadı: {exc}") from exc

    if not hedef.exists() or hedef.stat().st_size == 0:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi("Medya yedeği oluşturulamadı: çıktı dosyası boş.")

    return hedef


def medya_yedek_yukle(dosya) -> Path:
    """Kullanıcının web formundan yüklediği bir medya arşivini `backups/` içine
    kaydeder (bkz. `yedekleme/forms.py: MedyaYedekYuklemeForm`).

    `yedek_yukle()` ile aynı ilke: hedef dosya adı bizim tarafımızdan üretilir,
    dosyanın gerçekten bir gzip arşivi olduğu baştaki imzayla doğrulanır — uzantı
    kontrolü tek başına yeterli değildir."""
    ilk_baytlar = dosya.read(len(GZIP_IMZASI))
    dosya.seek(0)
    if ilk_baytlar != GZIP_IMZASI:
        raise YedekHatasi("Geçersiz dosya: bir gzip (.tar.gz) arşivi değil.")

    BACKUP_DIR.mkdir(exist_ok=True)
    zaman = datetime.now().strftime("%Y%m%d_%H%M%S")
    hedef = BACKUP_DIR / f"{MEDYA_YEDEK_ONEKI}disaridan_{zaman}{MEDYA_YEDEK_UZANTISI}"

    try:
        with open(hedef, "wb") as f:
            for parca in dosya.chunks():
                f.write(parca)
    except OSError as exc:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi(f"Dosya kaydedilemedi: {exc}") from exc

    if hedef.stat().st_size == 0:
        hedef.unlink(missing_ok=True)
        raise YedekHatasi("Yüklenen dosya boş.")

    return hedef


def _tahta_yollari() -> tuple[Path, Path]:
    """Geri yüklemede yazılacak yerler: (anahtar dosyası, paket klasörü)."""
    from tahtalar.services import apt_deposu, depo_anahtari

    return depo_anahtari.ANAHTAR_DOSYASI, apt_deposu.ARSIV_KLASORU


def _tahta_paketi_mi(ad: str) -> bool:
    from tahtalar.services import apt_deposu

    return bool(apt_deposu._ARSIV_KALIBI.match(ad))


def _sistem_dosyalarini_ekle(tf: tarfile.TarFile) -> None:
    """Tahta depo anahtarını ve paket arşivini `SISTEM_ONEKI` altına ekler.
    Okunamayan dosya medya yedeğini bozmaz; atlanır ve log'a yazılır."""
    from tahtalar.services import apt_deposu, depo_anahtari

    anahtar = depo_anahtari.anahtar_dosyasi()
    ekler = [(anahtar, _TAHTA_ANAHTARI)] if anahtar else []
    ekler += [
        (yol, f"{_TAHTA_PAKETLERI}/{ad}")
        for ad, yol in sorted(apt_deposu.arsivdeki_paketler().items())
    ]
    for kaynak, ad in ekler:
        try:
            tf.add(kaynak, arcname=ad)
        except OSError as exc:
            log.warning("Medya yedeğine eklenemedi (%s): %s", kaynak, exc)


def _sistem_uyesi_mi(ad: str) -> bool:
    ad = ad.removeprefix("./")
    return ad == SISTEM_ONEKI or ad.startswith(SISTEM_ONEKI + "/")


def _atomik_yaz(hedef: Path, veri: bytes, mod: int) -> None:
    hedef.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    gecici = hedef.with_name(f".{hedef.name}.{os.getpid()}.tmp")
    fd = os.open(gecici, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mod)
    with os.fdopen(fd, "wb") as f:
        f.write(veri)
    os.chmod(gecici, mod)
    os.replace(gecici, hedef)


def _sistem_dosyalarini_geri_yukle(tf: tarfile.TarFile, uyeler: list[tarfile.TarInfo]) -> list[str]:
    """Arşivdeki tahta dosyalarını asıl yerlerine yazar → kullanıcıya notlar.

    Anahtar: arşivdeki geçerliyse yazılır (yalnızca sahibi okur); mevcut anahtar
    farklıysa `.onceki` uzantısıyla saklanır. Paketler: yalnızca eksik olanlar
    eklenir, mevcut arşiv silinmez/değiştirilmez."""
    anahtar_yolu, paket_klasoru = _tahta_yollari()
    notlar = []
    eklenen_paket = 0
    for uye in uyeler:
        ad = uye.name.removeprefix("./")
        if not uye.isfile():
            continue
        veri = tf.extractfile(uye).read()
        if ad == _TAHTA_ANAHTARI:
            try:
                icerik = json.loads(veri)
                if len(bytes.fromhex(icerik["tohum"])) != 32 or not isinstance(icerik["olusturma"], int):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                notlar.append("Arşivdeki tahta depo anahtarı bozuk; geri yüklenmedi.")
                continue
            if anahtar_yolu.is_file():
                mevcut = anahtar_yolu.read_bytes()
                if mevcut == veri:
                    continue
                _atomik_yaz(anahtar_yolu.with_name(anahtar_yolu.name + ".onceki"), mevcut, 0o600)
                notlar.append(
                    "Tahta depo anahtarı yedektekiyle değiştirildi; önceki anahtar "
                    f"{anahtar_yolu.name}.onceki olarak saklandı."
                )
            else:
                notlar.append("Tahta depo anahtarı geri yüklendi.")
            _atomik_yaz(anahtar_yolu, veri, 0o600)
        elif ad.startswith(_TAHTA_PAKETLERI + "/"):
            dosya_adi = ad.rsplit("/", 1)[1]
            if not _tahta_paketi_mi(dosya_adi) or (paket_klasoru / dosya_adi).exists():
                continue
            paket_klasoru.mkdir(mode=0o755, parents=True, exist_ok=True)
            _atomik_yaz(paket_klasoru / dosya_adi, veri, 0o644)
            eklenen_paket += 1
    if eklenen_paket:
        notlar.append(f"{eklenen_paket} tahta paketi arşive geri yüklendi.")
    return notlar


def medya_arsiv_bilgisi(yol: Path) -> MedyaArsivBilgisi:
    """Bir medya arşivini hiçbir yere açmadan içindeki dosya sayısını ve toplam
    (sıkıştırılmamış) boyutunu okur — geri yükleme öncesi kullanıcıya özet
    göstermek içindir."""
    try:
        with tarfile.open(yol, "r:gz") as tf:
            dosyalar = [u for u in tf.getmembers() if u.isfile()]
    except (tarfile.TarError, OSError) as exc:
        raise YedekHatasi(f"Medya arşivi okunamadı: {exc}") from exc

    uyeler = [u for u in dosyalar if not _sistem_uyesi_mi(u.name)]
    sistem = [u.name.removeprefix("./") for u in dosyalar if _sistem_uyesi_mi(u.name)]
    return MedyaArsivBilgisi(
        dosya_sayisi=len(uyeler),
        toplam_boyut_mb=round(sum(u.size for u in uyeler) / (1024 * 1024), 2),
        tahta_anahtari=_TAHTA_ANAHTARI in sistem,
        tahta_paket_sayisi=sum(ad.startswith(_TAHTA_PAKETLERI + "/") for ad in sistem),
    )


def medya_yedek_sil(dosya_adi: str) -> None:
    yol = medya_guvenli_yol(dosya_adi)
    yol.unlink()


def _media_icerigini_temizle() -> None:
    """`MEDIA_DIR`'in KENDİSİNİ silmeden yalnızca içeriğini boşaltır — dizin nesnesi
    (dolayısıyla `kurulumcu`'nun üzerine koyduğu sahiplik/setgid biti, bkz.
    `servis_kullanicisi.calisma_zamani_dosyalarini_devret`) korunur. Yeniden
    oluşturulsaydı akalsite'ın kendi birincil grubuyla (www-data değil) yaratılır
    ve nginx bir daha `media/`'yi okuyamazdı."""
    for oge in MEDIA_DIR.iterdir():
        if oge.is_dir() and not oge.is_symlink():
            shutil.rmtree(oge)
        else:
            oge.unlink()


def _cikarilan_izinleri_duzelt() -> None:
    """`tarfile.extractall`, arşivdeki mod bitlerini olduğu gibi uygular — bu
    genelde zaten doğrudur (arşivlenen `media/` de aynı şekilde izinliydi) ama
    farklı bir ortamdan yüklenmiş bir arşivde umask'a bağlı sürprizlere karşı
    nginx'in okuyabilmesini burada da açıkça garanti ediyoruz (bkz.
    `kurulumcu/servis_kullanicisi.py: statik_dosyalari_erisilebilir_yap` ile aynı
    ilke). Sahiplik zaten `akalsite`'ta olduğundan (bu süreç extract ediyor) sudo
    gerekmez."""
    for kok, dizinler, dosyalar in os.walk(MEDIA_DIR):
        for ad in dizinler:
            (Path(kok) / ad).chmod(0o755)
        for ad in dosyalar:
            (Path(kok) / ad).chmod(0o644)


def medya_yedek_geri_yukle(dosya_adi: str) -> list[str]:
    """Seçilen medya arşivini `media/`'ye geri yükler — `media/` içindeki MEVCUT
    TÜM içerik önce silinir, ardından arşiv açılır (pg_restore'un `--clean`'iyle
    aynı "tam değiştirme" ilkesi).

    Çağıran view, geri yükleme öncesi doğrulama metnini kontrol etmiş ve ayrıca bir
    güvenlik yedeği (`medya_yedek_olustur`) almış olmalıdır — bu fonksiyon yalnızca
    fiziksel silme+açma işlemini yapar, ek bir onay/güvenlik adımı içermez.

    `filter="data"` (Python 3.12+) mutlak yollara/`../` ile dizin dışına çıkmaya
    ve cihaz dosyası gibi olağandışı üyelere karşı korur — arşiv yalnızca
    `mudur_yardimcisi_required` yetkili bir kullanıcı tarafından yüklenebilse de
    ek bir savunma katmanı olarak burada tutuluyor.

    `SISTEM_ONEKI` altındaki tahta dosyaları `media/`'ye açılmaz; asıl yerlerine
    yazılır (bkz. `_sistem_dosyalarini_geri_yukle`). Döner: kullanıcıya notlar."""
    yol = medya_guvenli_yol(dosya_adi)
    MEDIA_DIR.mkdir(exist_ok=True)

    try:
        _media_icerigini_temizle()
        with tarfile.open(yol, "r:gz") as tf:
            uyeler = tf.getmembers()
            tf.extractall(
                path=MEDIA_DIR,
                members=[u for u in uyeler if not _sistem_uyesi_mi(u.name)],
                filter="data",
            )
            _cikarilan_izinleri_duzelt()
            return _sistem_dosyalarini_geri_yukle(
                tf, [u for u in uyeler if _sistem_uyesi_mi(u.name)]
            )
    except (tarfile.TarError, OSError) as exc:
        raise YedekHatasi(f"Medya geri yüklenirken hata oluştu: {exc}") from exc
