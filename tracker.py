import json
import os
import randomrandom
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

# Bot korumasını aşmak için önce Chrome TLS kimliği taklit eden curl_cffi denenecek,
# sayfa JavaScript gerektiriyorsa otomatik olarak gizli Playwright tarayıcısı devreye girecek.
try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


# =====================================================================
# AYARLAR VE SABİTLER
# =====================================================================
PRODUCTS_FILE = "products.json"
ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")
MAX_HISTORY_LENGTH = 10  # Web arayüzündeki mini grafik için tutulacak son fiyat sayısı

STORE_NAMES = {
    "amazon": "Amazon TR",
    "trendyol": "Trendyol",
    "hepsiburada": "Hepsiburada",
    "n11": "N11",
    "other": "Mağaza",
}

DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}


# =====================================================================
# FİYAT METNİNİ SAYIYA ÇEVİRME (TÜRKÇE VE JSON UYUMLU)
# =====================================================================
def parse_price(raw_value: Any, from_json: bool = False) -> Optional[float]:
    """
    Farklı formatlardaki fiyat verilerini ('11.299,90 TL', '11299.90', '1.450 TL', 899.9)
    güvenli bir şekilde float sayıya dönüştürür.
    """
    if raw_value is None:
        return None

    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
        return round(val, 2) if val > 0 else None

    text = str(raw_value).strip()
    if not text:
        return None

    # Para birimi sembollerini ve gereksiz karakterleri temizle
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned:
        return None

    try:
        # Durum 1: Hem nokta hem virgül varsa (Örn: 11.299,90 veya 11,299.90)
        if "." in cleaned and "," in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                # Türkçe standart: nokta binlik ayracı, virgül kuruş ayracı
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                # İngilizce standart: virgül binlik ayracı, nokta kuruş ayracı
                cleaned = cleaned.replace(",", "")

        # Durum 2: Sadece virgül varsa (Örn: 11299,90 veya 850,5)
        elif "," in cleaned:
            cleaned = cleaned.replace(",", ".")

        # Durum 3: Sadece nokta varsa (Örn: HTML'de '11.299' binlik veya JSON'da '11299.99' kuruş)
        elif "." in cleaned:
            if not from_json and re.match(r"^\d{1,3}(\.\d{3})+$", cleaned):
                # Noktadan sonra tam 3 basamak varsa Türkçe binlik ayracıdır (Örn: 12.499 -> 12499)
                cleaned = cleaned.replace(".", "")

        price = round(float(cleaned), 2)
        # Mantıksız sıfır/negatif değerleri ele
        return price if price > 0 else None
    except ValueError:
        return None


# =====================================================================
# ÇOK KATMANLI FİYAT VE ÜRÜN ADI AYIKLAMA MOTORU
# =====================================================================
def extract_from_json_ld(soup: BeautifulSoup) -> Tuple[Optional[float], Optional[str]]:
    """
    1. Katman: Sayfa kaynağındaki yapısal Google ürün verisini (JSON-LD) okur.
    Trendyol, Hepsiburada ve N11 görsel tasarımı değiştirse bile bu alan standart kalır.
    """
    scripts = soup.find_all("script", type="application/ld+json")

    for script in scripts:
        raw_script = script.string or script.get_text()
        if not raw_script:
            continue

        try:
            data = json.loads(raw_script.strip())
        except json.JSONDecodeError:
            continue

        # JSON-LD bazen liste, bazen tek sözlük, bazen de @graph altında gelir
        candidates: List[Dict[str, Any]] = []
        if isinstance(data, list):
            candidates.extend([item for item in data if isinstance(item, dict)])
        elif isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                candidates.extend([item for item in data["@graph"] if isinstance(item, dict)])
            else:
                candidates.append(data)

        for item in candidates:
            item_type = str(item.get("@type", "")).lower()
            if "product" not in item_type:
                continue

            title = item.get("name")
            offers = item.get("offers")

            # Varyantlı ürünlerde (örneğin Trendyol grup ürünlerinde) hasVariant kontrolü
            if not offers and isinstance(item.get("hasVariant"), list) and item["hasVariant"]:
                first_variant = item["hasVariant"][0]
                if isinstance(first_variant, dict):
                    offers = first_variant.get("offers")
                    title = title or first_variant.get("name")

            price = _extract_price_from_offers(offers)
            if price:
                return price, str(title).strip() if title else None

    return None, None


def _extract_price_from_offers(offers: Any) -> Optional[float]:
    """JSON-LD içindeki 'offers' alanından en uygun fiyatı ayıklar."""
    if not offers:
        return None

    if isinstance(offers, list):
        for offer in offers:
            price = _extract_price_from_offers(offer)
            if price:
                return price
        return None

    if isinstance(offers, dict):
        # Önce indirimli/güncel fiyat alanlarını kontrol et
        for key in ("price", "lowPrice", "highPrice"):
            if key in offers:
                parsed = parse_price(offers[key], from_json=True)
                if parsed:
                    return parsed
        # İç içe priceSpecification kontrolü
        if "priceSpecification" in offers:
            return _extract_price_from_offers(offers["priceSpecification"])

    return None


def extract_from_meta_tags(soup: BeautifulSoup) -> Tuple[Optional[float], Optional[str]]:
    """2. Katman: OpenGraph ve ürün meta etiketlerinden fiyat/başlık okur."""
    price = None
    title = None

    meta_price_selectors = [
        ("property", "product:price:amount"),
        ("property", "og:price:amount"),
        ("name", "twitter:data1"),
        ("itemprop", "price"),
    ]

    for attr, val in meta_price_selectors:
        tag = soup.find("meta", attrs={attr: val})
        if tag and tag.get("content"):
            price = parse_price(tag["content"], from_json=True)
            if price:
                break

    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        title = og_title["content"].strip()

    return price, title


def extract_from_store_selectors(soup: BeautifulSoup, html: str, store: str) -> Tuple[Optional[float], Optional[str]]:
    """
    3. Katman: 4 büyük alışveriş sitesine özel HTML/CSS seçicileri ve gömülü state okuma.
    """
    price: Optional[float] = None
    title: Optional[str] = None

    if store == "amazon":
        # Ürün başlığı
        title_el = soup.select_one("#productTitle")
        if title_el:
            title = title_el.get_text(strip=True)

        # Amazon TR tam sayı + kuruş birleştirme (en doğru sonucu verir)
        whole_el = soup.select_one(
            "#corePriceDisplay_desktop_feature_div .a-price-whole, "
            "#corePrice_feature_div .a-price-whole, "
            ".apexPriceToPay .a-price-whole"
        )
        fraction_el = soup.select_one(
            "#corePriceDisplay_desktop_feature_div .a-price-fraction, "
            "#corePrice_feature_div .a-price-fraction, "
            ".apexPriceToPay .a-price-fraction"
        )
        if whole_el:
            whole_text = re.sub(r"[^\d]", "", whole_el.get_text())
            frac_text = re.sub(r"[^\d]", "", fraction_el.get_text()) if fraction_el else "00"
            if whole_text:
                price = parse_price(f"{whole_text}.{frac_text}", from_json=True)

        # Yedek Amazon seçicileri
        if not price:
            for sel in [
                "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
                ".apexPriceToPay .a-offscreen",
                "#priceblock_ourprice",
                "#priceblock_dealprice",
            ]:
                el = soup.select_one(sel)
                if el:
                    price = parse_price(el.get_text())
                    if price:
                        break

    elif store == "trendyol":
        title_el = soup.select_one("h1.pr-new-br, h1[data-testid='product-title']")
        if title_el:
            title = title_el.get_text(" ", strip=True)

        # Sepette indirim / güncel satış fiyatı öncelikli seçiciler
        for sel in [
            ".campaign-price-content .new-price",
            ".ty-plus-price-discounted-price",
            "[data-testid='price-current-price']",
            ".product-price-container .prc-dsc",
            ".prc-box-dscntd",
            ".prc-dsc",
            ".prc-slg",
        ]:
            el = soup.select_one(sel)
            if el:
                price = parse_price(el.get_text())
                if price:
                    break

        # Yedek: Trendyol sayfa içi JS state verisinden yakalama
        if not price:
            match = re.search(r'"discountedPrice"\s*:\s*\{\s*"text"\s*:\s*"([^"]+)"', html)
            if not match:
                match = re.search(r'"sellingPrice"\s*:\s*\{\s*"text"\s*:\s*"([^"]+)"', html)
            if match:
                price = parse_price(match.group(1))

    elif store == "hepsiburada":
        title_el = soup.select_one("h1#product-name, h1[data-test-id='title']")
        if title_el:
            title = title_el.get_text(strip=True)

        for sel in [
            "[data-test-id='price-current-price']",
            "[data-test-id='checkout-price']",
            "span[itemprop='price']",
            ".product-price-wrapper .price",
        ]:
            el = soup.select_one(sel)
            if el:
                content_attr = el.get("content")
                price = parse_price(content_attr, from_json=True) if content_attr else parse_price(el.get_text())
                if price:
                    break

    elif store == "n11":
        title_el = soup.select_one("h1.proName")
        if title_el:
            title = title_el.get_text(strip=True)

        # N11 gizli fiyat inputu veya görünür yeni fiyat etiketi
        hidden_input = soup.select_one("input#productDisplayPrice")
        if hidden_input and hidden_input.get("value"):
            price = parse_price(hidden_input["value"], from_json=True)

        if not price:
            for sel in [".newPrice ins", ".priceContainer .newPrice", "[itemprop='price']"]:
                el = soup.select_one(sel)
                if el:
                    price = parse_price(el.get("content") or el.get_text())
                    if price:
                        break

    return price, title


def parse_product_html(html: str, store: str) -> Tuple[Optional[float], Optional[str]]:
    """Üç katmanı sırasıyla çalıştırarak en güvenilir fiyat ve ürün adını döndürür."""
    soup = BeautifulSoup(html, "html.parser")

    # Mağazaya özel CSS seçicileri (sepette ek indirimleri yakalamada çok başarılıdır)
    css_price, css_title = extract_from_store_selectors(soup, html, store)
    # JSON-LD yapısal verisi
    ld_price, ld_title = extract_from_json_ld(soup)
    # Meta etiketleri
    meta_price, meta_title = extract_from_meta_tags(soup)

    # Başlık önceliği: CSS -> JSON-LD -> Meta
    final_title = css_title or ld_title or meta_title

    # Fiyat önceliği: Hem CSS hem JSON-LD bulunduysa kampanyalı düşük fiyatı tercih et (ör. sepette indirim),
    # ancak hatalı 1 TL gibi alakasız değerlere karşı kontrol yap.
    valid_prices = [p for p in (css_price, ld_price) if p is not None and p > 5]
    if valid_prices:
        final_price = min(valid_prices)
    else:
        final_price = css_price or ld_price or meta_price

    return final_price, final_title


# =====================================================================
# SAYFA İNDİRME KATMANI (HIZLI CHROME TAKLİDİ + PLAYWRIGHT YEDEĞİ)
# =====================================================================
def fetch_with_curl_cffi(url: str) -> Optional[str]:
    """Gerçek Chrome TLS parmak iziyle hızlı istek atar."""
    if cffi_requests is None:
        return None

    try:
        response = cffi_requests.get(
            url,
            impersonate="chrome124",
            headers=DEFAULT_HEADERS,
            timeout=20,
            allow_redirects=True,
        )
        if response.status_code == 200 and len(response.text) > 2000:
            return response.text
    except Exception as exc:
        print(f"  [Uyarı] Hızlı istek başarısız oldu ({exc}), tarayıcı moduna geçilecek.")
    return None


def fetch_with_playwright(url: str) -> Optional[str]:
    """Bot korumasını veya dinamik JavaScript sayfalarını gerçek tarayıcı ile açar."""
    if sync_playwright is None:
        print("  [Hata] Playwright kurulu değil!")
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            context = browser.new_context(
                locale="tr-TR",
                timezone_id="Europe/Istanbul",
                viewport={"width": 1366, "height": 768},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            # Otomasyon izlerini gizle
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            # Dinamik fiyat bileşenlerinin yüklenmesi için kısa bekleme
            page.wait_for_timeout(3000)
            html = page.content()
            browser.close()
            return html
    except Exception as exc:
        print(f"  [Hata] Tarayıcı ile sayfa açılamadı: {exc}")
        return None


def scrape_product(url: str, store: str) -> Tuple[Optional[float], Optional[str]]:
    """Önce hızlı yöntemi dener, fiyat çıkmazsa gizli tarayıcıyı devreye sokar."""
    html = fetch_with_curl_cffi(url)
    if html:
        price, title = parse_product_html(html, store)
        if price is not None:
            return price, title

    print("  -> Dinamik tarayıcı (Playwright) ile kontrol ediliyor...")
    html_pw = fetch_with_playwright(url)
    if html_pw:
        return parse_product_html(html_pw, store)

    return None, None


# =====================================================================
# TELEGRAM BİLDİRİM GÖNDERİCİ
# =====================================================================
def send_telegram_notification(message_html: str) -> bool:
    """
    GitHub Secrets içine tanımlayacağımız TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID
    bilgilerini kullanarak anlık mesaj gönderir. Ek kütüphane gerektirmez.
    """
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not bot_token or not chat_id:
        print("  [Bilgi] Telegram anahtarları tanımlı değil, bildirim konsola yazdırıldı.")
        return False

    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": message_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        }
    ).encode("utf-8")

    try:
        req = urllib.request.Request(api_url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as exc:
        print(f"  [Hata] Telegram bildirimi gönderilemedi: {exc}")
        return False


def format_tl(amount: float) -> str:
    """Sayıyı okunaklı Türk Lirası formatına çevirir (Örn: 11.299 ₺)."""
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if formatted.endswith(",00"):
        formatted = formatted[:-3]
    return f"{formatted} ₺"


# =====================================================================
# ANA ÇALIŞMA DÖNGÜSÜ
# =====================================================================
def detect_store(url: str) -> str:
    lower = url.lower()
    if "amazon.com" in lower:
        return "amazon"
    if "trendyol.com" in lower or "ty.gl" in lower:
        return "trendyol"
    if "hepsiburada.com" in lower or "hb.biz" in lower:
        return "hepsiburada"
    if "n11.com" in lower:
        return "n11"
    return "other"


def main() -> None:
    if not os.path.exists(PRODUCTS_FILE):
        print(f"{PRODUCTS_FILE} bulunamadı. Takip edilecek ürün yok.")
        return

    with open(PRODUCTS_FILE, "r", encoding="utf-8") as f:
        products: List[Dict[str, Any]] = json.load(f)

    if not products:
        print("Takip listesi boş.")
        return

    now_str = datetime.now(ISTANBUL_TZ).strftime("%d.%m %H:%M")
    print(f"=== FiyatRadarı Kontrolü Başladı ({now_str}) | Toplam Ürün: {len(products)} ===")

    changes_made = False

    for index, product in enumerate(products, start=1):
        url = product.get("url", "").strip()
        if not url:
            continue

        store = product.get("store") or detect_store(url)
        product["store"] = store
        name = product.get("name", "Ürün")

        print(f"\n[{index}/{len(products)}] Kontrol ediliyor ({STORE_NAMES.get(store, store)}): {name}")

        new_price, scraped_title = scrape_product(url, store)

        if new_price is None:
            print("  [!] Fiyat okunamadı, mevcut veri korunuyor.")
            continue

        # Eğer ürün adı otomatik geçici isimse gerçek ürün adıyla güncelle
        if scraped_title and (
            "İlk kontrolde güncellenecek" in name or len(name.strip()) < 5
        ):
            product["name"] = scraped_title[:120]
            name = product["name"]

        old_price = product.get("currentPrice")
        initial_price = product.get("initialPrice")
        target_price = float(product.get("targetPrice") or 0)
        notify_any_drop = bool(product.get("notifyAnyDrop", True))
        last_notified_price = product.get("lastNotifiedPrice")

        # İlk kez fiyat alınıyorsa başlangıç fiyatını kaydet
        if initial_price is None:
            product["initialPrice"] = new_price
            initial_price = new_price

        product["previousPrice"] = old_price if old_price is not None else new_price
        product["currentPrice"] = new_price
        product["lastChecked"] = now_str

        # Fiyat geçmişini (sparkline grafiği için) güncelle
        history: List[float] = list(product.get("history") or [])
        if not history or history[-1] != new_price:
            history.append(new_price)
        product["history"] = history[-MAX_HISTORY_LENGTH:]

        changes_made = True
        print(f"  [OK] Güncel Fiyat: {format_tl(new_price)} (Hedef: {format_tl(target_price)})")

        # -----------------------------------------------------------------
        # BİLDİRİM KARAR MEKANİZMASI (Aynı fiyat için tekrar mesaj atmaz!)
        # -----------------------------------------------------------------
        is_target_hit = target_price > 0 and new_price <= target_price
        is_price_dropped = old_price is not None and new_price < old_price
        already_notified_same_or_lower = (
            last_notified_price is not None and new_price >= float(last_notified_price)
        )

        # Fiyat tekrar yükseldiyse bildirim kilidini sıfırla ki yeniden düşünce haber versin
        if last_notified_price is not None and new_price > float(last_notified_price):
            product["lastNotifiedPrice"] = None
            already_notified_same_or_lower = False

        should_notify = False
        alert_header = ""

        if is_target_hit and not already_notified_same_or_lower:
            should_notify = True
            alert_header = "🎯 <b>HEDEF FİYATA İNDİ!</b>"
        elif notify_any_drop and is_price_dropped and not already_notified_same_or_lower:
            should_notify = True
            alert_header = "🟢 <b>FİYAT DÜŞTÜ!</b>"

        if should_notify:
            store_label = STORE_NAMES.get(store, "Mağaza")
            ref_price = old_price if old_price is not None else initial_price
            diff_line = ""
            if ref_price and ref_price > new_price:
                drop_pct = round(((ref_price - new_price) / ref_price) * 100, 1)
                diff_line = f"📉 Eski Fiyat: <s>{format_tl(ref_price)}</s> (%{drop_pct} İndirim)\n"

            msg = (
                f"{alert_header}\n\n"
                f"🏪 <b>Mağaza:</b> {store_label}\n"
                f"📦 <b>Ürün:</b> {name}\n"
                f"💰 <b>Güncel Fiyat:</b> <b>{format_tl(new_price)}</b>\n"
                f"{diff_line}"
                f"🎯 <b>Hedefin:</b> {format_tl(target_price)}\n\n"
                f"🔗 <a href=\"{url}\">Ürüne Gitmek İçin Tıkla</a>"
            )

            sent = send_telegram_notification(msg)
            if sent:
                print("  [Telegram] İndirim bildirimi cebine gönderildi!")
            product["lastNotifiedPrice"] = new_price

        # Sitelerin bot korumasına takılmamak için ürünler arası 2-5 sn rastgele bekleme
        if index < len(products):
            time.sleep(random.uniform(2.0, 4.5))

    if changes_made:
        with open(PRODUCTS_FILE, "w", encoding="utf-8") as f:
            json.dump(products, f, ensure_ascii=False, indent=2)
        print(f"\n=== {PRODUCTS_FILE} başarıyla güncellendi. ===")


if __name__ == "__main__":
    main()
