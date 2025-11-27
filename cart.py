import json
import logging
import os
import re
from typing import List, Optional

import jwt
from babel.numbers import format_decimal
from cachetools import cached
from flask import Response
from urllib3.exceptions import DecodeError

from main import constants
from main.cart_api.shipping_info_api import ShippingInfoApiHandler
from main.common.common_util import handle_and_log_exception
from main.common.error_handling import InvalidAccessTokenException
from main.common.logging_util import get_json_logger, extract_status_code
from main.common.price_util import negative_discount_label
from main.common.request import Request
from main.common.request_util import set_cart_special_headers
from main.common.response_util import check_response_with_text
from main.common.translation_s3_handler import TranslationS3Handler
from main.constants import GREY, RED, COUNTRY_SHORT_NAME_MAP
from main.context.website import Website
from main.price_formatter_api.price_formatter_api import (
    SHOPS_WITH_DUAL_CURRENCY,
    create_or_get_price_formatter_object,
)

FIRST_ORDER_DISCOUNT = "FirstOrderDiscount"
UI_TYPE = "uiType"
ZERO = 0
AUTO_SHIPMENT = "autoShipment"
CART_SUBSCRIPTION = "cartSubscription"
SET_CART_SUBSCRIPTION_DETAILS = "setCartSubscriptionDetails"

CART_MESSAGE_TYPE_LIST = [
    "checkout.max.order.value",
    "general.article.buy.limit",
    "general.coupon.invalid.articleOutOfStock",
    "shop.checkout.savingsplan.removed",
    "checkout.stock.cart.item.quantity.reduced",
    "checkout.stock.cart.item.removed",
    "checkout.coupon.savings.plan.conflict.message",
    "checkout.coupon.discount.group.savings.plan.conflict.message",
    "checkout.overview.noshippingvalue",
    "shop.checkout.scaled.discount.added",
    "shop.checkout.scaled.discount.with.promo.added",
    "shop.checkout.scaled.discount.available",
    "shop.checkout.scaled.discount.promo.message",
]

LOYALTY_MESSAGE_TYPE_LIST = [
    "loyalty.benefits.coupon.discount.group.conflict",
    "loyalty.benefits.coupon.freebie.stock.not.available",
    "loyalty.benefits.coupon.code.not.valid.for.site",
    "loyalty.benefits.coupon.already.used",
    "loyalty.benefits.coupon.expired",
    "loyalty.benefits.coupon.minimum.value.not.reached",
    "loyalty.benefits.coupon.not.active.yet",
    "loyalty.benefits.coupon.not.found",
    "loyalty.benefits.coupon.product.group.not.valid",
    "loyalty.benefits.coupon.product.coupon.minimum.value.not.reached",
    "loyalty.benefits.combination.conflict",
    "loyalty.benefits.coupon.deactivated",
    "loyalty.benefits.coupon.only.for.new.customer",
    "loyalty.benefits.coupon.processing.failure",
    "loyalty.benefits.coupon.savings.plan.conflict",
    "loyalty.benefits.coupon.only.for.logged.customer",
    "loyalty.benefits.coupon.not.matching.bound.customer",
    "loyalty.benefits.coupon.not.valid.for.order.source",
    "loyalty.benefits.discount.group.minimum.value.not.reached",
    "loyalty.benefits.coupon.applied",
    "loyalty.benefits.product.group.not.valid.for.coupon",
    "loyalty.benefits.savings.plan.processing.failure",
    "loyalty.benefits.discount.group.processing.failure",
    "loyalty.benefits.abd.processing.failure",
    "loyalty.benefits.coupon.product.group.not.valid.info",
    "loyalty.benefits.autoshipment.processing.failure",
    "loyalty.benefits.first.order.discount.capping.value.reached",
    "loyalty.benefits.first.order.discount",
    "loyalty.benefits.first.order.discount.conflict",
    "loyalty.benefits.coupon.freebie.not.available",
    "loyalty.benefits.coupon.not.first.time.app.user",
    "loyalty.benefits.coupon.not.valid.for.guest.account",
]

FOD_MESSAGE_IGNORE_LIST = [
    "loyalty.benefits.first.order.discount.capping.value.reached",
    "loyalty.benefits.first.order.discount",
    "loyalty.benefits.first.order.discount.conflict",
]

DISPLAY_AS_COUPON_LIST = ["loyalty.benefits.first.order.discount.capping.value.reached"]
CART_MESSAGE_FIELD = "cartMessages"
CART_MESSAGE_KEY = "messageKey"
CART_MORE_MESSAGE_KEY = "moreMessageKey"
ANCHOR_TAG_REGEX = r"<a[^>]+href=\"(.*?)\"[^>]*>(.*?)</a>"

OVERWEIGHT_MESSAGE_KEY = (
    constants.MOBILE_TRANSLATION_PREFIX + "checkout.overweight.modal.info"
)
CHECKOUT_CART_OFFER = "/v1/checkout/cart-offer"


@cached(cache={})
def create_or_get_website_object(site_id, stage, language):
    return Website(site_id, stage, language)


def _convert_to_json(response_obj: Response) -> dict:
    return json.loads(response_obj.text)


json_logger = get_json_logger()


class CartApiHandler:
    """
    This API handler calls 1 API to get cart information :
    Get Cart API : https://cart-api.prod.zooplus.net/swagger-ui.html#!/Cart32API/getCartBySid
    Message keys in the cart response are translated via TranslationS3Handler (source: Lokalise)
    """

    def __init__(
        self,
        translation_handler: TranslationS3Handler,
        stage,
        site_id,
        access_token,
        cart_sid,
        request_args=None,
        request=None,
        request_headers=None,
    ):
        self.marketplace_enabled_for_sites = json.loads(
            os.getenv("marketplace_enabled_for_sites", "[]")
        )

        self.stage = stage
        self.request_args = request_args
        self.site_id = site_id
        self.cart_sid = cart_sid
        self.request = request
        self.customer_id = ""

        if access_token is not None:
            try:
                token_content = jwt.decode(
                    access_token, options={"verify_signature": False}
                )
            except DecodeError:
                raise InvalidAccessTokenException()
            self.customer_id = token_content["customerId"]
        # self.cart_sid = "CB16A1BB8D0BE18A7CB0777DAB1B8E7D-1629279639210"
        self.website = create_or_get_website_object(site_id, stage, None)
        if request_headers is None:
            request_headers = {}
        self.request_headers = request_headers
        self.request_headers = set_cart_special_headers(self.request_headers)
        self.request_headers["X-Site-ID"] = str(site_id)
        self.request_headers["X-Shop-Channel"] = "APP"
        self.x_caller = ""
        if self.request_headers["X-Original-Caller"]:
            self.x_caller = str(self.request_headers["X-Original-Caller"])
        if self.customer_id != "":
            self.request_headers["x-customer-id"] = str(self.customer_id)
        self.translation_handler = translation_handler
        self.cart_request_timeout = float(os.getenv("cart_request_timeout", "1"))
        self.autoshipment_fod_cap = self.website.fod_cap
        self.shipping_info_helper = ShippingInfoApiHandler(
            TranslationS3Handler(), stage, site_id, None, None, None
        )

    def create_get_cart_base_url(self):
        return os.getenv("cart_api_url")

    def create_get_cart_path(self, query_param):
        return "/v1/cart/{}".format(query_param)

    def create_get_cart_url(self, query_param=""):
        return self.create_get_cart_base_url() + self.create_get_cart_path(query_param)

    @handle_and_log_exception
    def get_cart(self):
        """
        Makes cart API calls and get cart json for the specified cart sid.
        :return: Cart API response with translated cart error message.
        """
        get_cart_request = Request(
            self.create_get_cart_url(self.cart_sid),
            self.request_args,
            self.request_headers,
            timeout=self.cart_request_timeout,
            cache_enabled=False,
            max_retry=3,
        )
        get_cart_response = get_cart_request.request()
        if check_response_with_text(get_cart_response):
            cart_response = _convert_to_json(get_cart_response)
            auto_shipment_response = None
            if self._cart_with_abo_articles(cart_response):
                if (
                    not self._is_abo_selected(cart_response)
                    and CART_SUBSCRIPTION in cart_response
                    and cart_response[CART_SUBSCRIPTION]["valid"] is False
                ):
                    self._add_payment_method_error(cart_response)
                else:
                    auto_shipment_response = self._make_auto_shipment_request(
                        cart_response
                    )

            shipment_info = None
            if self.site_id < 100:
                shipment_info = self._get_free_shipment_info(cart_response["cartId"])

            processed_get_cart_response = self.process_cart_response(
                cart_response, auto_shipment_response, shipment_info
            )
            return Response(
                json.dumps(processed_get_cart_response),
                status=get_cart_response.status_code,
                headers={"Content-Type": get_cart_response.headers["Content-Type"]},
            )
        return Response(
            get_cart_response.text,
            status=get_cart_response.status_code,
            headers={"Content-Type": get_cart_response.headers["Content-Type"]},
        )

    def _get_free_shipment_info(self, cart_id: int) -> dict:
        """
        Call Shipping-fee API to get the free shipping info
        """
        request_body = {
            "siteId": self.site_id,
            "country": COUNTRY_SHORT_NAME_MAP.get(self.site_id),
        }
        updated_req_headers = dict()
        updated_req_headers["X-Caller-Version"] = self.request_headers.get(
            "X-Caller-Version"
        )
        updated_req_headers["X-Caller"] = self.request_headers.get("X-Caller")
        updated_req_headers["X-Cart-Id"] = str(cart_id)
        updated_req_headers["Content-Type"] = constants.APPLICATION_JSON_CONTENT_TYPE
        request_url = f"{self.shipping_info_helper.create_free_shipping_info_url()}?siteId={self.site_id}&cartId={cart_id}"
        free_shipment_info = Request(
            request_url,
            self.request_args,
            request=json.dumps(request_body),
            request_method="POST",
            timeout=constants.REQUEST_TIMEOUT,
            request_headers=updated_req_headers,
            override_body=True,
            cache_enabled=False,
        ).request()
        return _convert_to_json(free_shipment_info)

    def _cart_with_abo_articles(self, cart_response: dict) -> bool:
        return "articles" in cart_response and self._contains_abo_eligible_products(
            cart_response
        )

    def _create_auto_shipment_req_body(self, cart_response: dict) -> dict:
        """
        Returns the request body for the /cart-offer endpoint of the Autoshipment API.
        """

        return {
            "siteDomain": self.website.domain,
            "cartArticles": self._get_cart_articles(cart_response),
            "deliveryRegion": cart_response.get("selectedDeliveryCountry"),
            "deliveryZipCode": cart_response.get("deliveryZipCode"),
            "deliveryCountry": cart_response.get("selectedDeliveryCountryIsoCode"),
        }

    @handle_and_log_exception
    def make_cart_action_request(self, path, request_method="PATCH"):
        """
        Makes Cart API patch calls(changeArticleQuantity/addCoupon/removeCoupon/setDeliveryCountry) and get updated
        cart json for the specified cart sid.
        FYI :
        1. Change Article Quantity : https://cart-api-release.private.zooplus.net/swagger-ui.html#!/Cart32API/
        changeArticleQuantity
        2. Add Coupon : https://cart-api-release.private.zooplus.net/swagger-ui.html#!/Cart32API/addCoupon
        3. Remove coupon : https://cart-api-release.private.zooplus.net/swagger-ui.html#!/Cart32API/removeCoupon
        4. Set delivery country : https://cart-api-release.private.zooplus.net/swagger-ui.html#!/Cart32API/
        setDeliveryCountry
        5. Remove savings plan : https://cart-api-release.private.zooplus.net/swagger-ui.html#!/Cart32API/
        removeSavingsPlanArticle
        :return: Cart API response with translated cart error message.
        """
        if (
            request_method == "PATCH"
            and path == "/changeArticleQuantity"
            and self.site_id not in self.marketplace_enabled_for_sites
        ):
            self.sanitize_request()

        if SET_CART_SUBSCRIPTION_DETAILS in path:
            self._week_to_days(self.request.data)
        change_quantity_cart_request = Request(
            self.create_get_cart_url(self.cart_sid) + path,
            self.request_args,
            self.request_headers,
            request_method=request_method,
            request=self.request,
            timeout=constants.REQUEST_TIMEOUT,
            cache_enabled=False,
        )
        change_quantity_cart_response = change_quantity_cart_request.request()
        if check_response_with_text(change_quantity_cart_response):
            change_qty_cart_response = _convert_to_json(change_quantity_cart_response)
            auto_shipment_response = None
            if self._cart_with_abo_articles(change_qty_cart_response):
                auto_shipment_response = self._make_auto_shipment_request(
                    change_qty_cart_response
                )

            shipment_info = None
            if self.site_id < 100:
                shipment_info = self._get_free_shipment_info(
                    change_qty_cart_response["cartId"]
                )
            change_qty_cart_response_obj = self.process_cart_response(
                change_qty_cart_response, auto_shipment_response, shipment_info
            )
            return Response(
                json.dumps(change_qty_cart_response_obj),
                status=change_quantity_cart_response.status_code,
                headers={
                    "Content-Type": change_quantity_cart_response.headers[
                        "Content-Type"
                    ]
                },
            )
        return Response(
            change_quantity_cart_response.text,
            status=change_quantity_cart_response.status_code,
            headers={
                "Content-Type": change_quantity_cart_response.headers["Content-Type"]
            },
        )

    def sanitize_request(self):
        if self.request and self.request.data:
            request_body = json.loads(self.request.data)
            if request_body.get("offerId"):
                if len(request_body["offerId"]) > 0 and request_body["offerId"][
                    -1
                ].startswith("1P_AUS"):
                    request_body["subscriptionSelected"] = True
                del request_body["offerId"]
            self.request.data = json.dumps(request_body)

    def _make_auto_shipment_request(
        self, get_cart_response: dict
    ) -> Optional[Response]:
        auto_shipment_request_body = self._create_auto_shipment_req_body(
            get_cart_response
        )

        try:
            return Request(
                self._create_auto_shipment_url(),
                request_method="POST",
                request_args=self.request_args,
                request_headers=self.request_headers,
                override_body=True,
                request=json.dumps(auto_shipment_request_body),
                cache_enabled=False,
            ).request()
        except IOError as error:
            json_logger.error(
                f"Received IO error from autoshipment-public-bff: {error}",
                extra={
                    "staus_code": extract_status_code(error),
                    "event_type": "make_autoshipment_request",
                },
            )
            return None

    def process_cart_response(
        self,
        get_cart_response: dict,
        auto_shipment_response_obj: Response,
        shipment_info: dict,
    ) -> dict:
        if get_cart_response is not None:
            if (
                get_cart_response.get(CART_MESSAGE_FIELD) is not None
                and len(get_cart_response.get(CART_MESSAGE_FIELD)) > ZERO
            ):
                self._process_cart_error_messages(get_cart_response)
            self._add_modified_price(get_cart_response)
            self.__add_secondary_prices_in_euro(get_cart_response)
            self._get_logistic_fee_overlay_text(get_cart_response)
            self._default_full_picture_url_in_logistic_fees(get_cart_response)
            self._modify_article_type_mapping(get_cart_response)
            self._add_auto_shipment_info(get_cart_response, auto_shipment_response_obj)
            self._add_free_shipment_info(get_cart_response, shipment_info)
            country_code_field = "selectedDeliveryCountry"
            country_name_field = "selectedDeliveryCountryName"
            country_code = get_cart_response.get(country_code_field)
            if country_code is not None:
                translated_country = self.translation_handler.translate_country(
                    country_code, self.website
                )
                get_cart_response[country_name_field] = translated_country
        return get_cart_response

    def _add_free_shipment_info(
        self, get_cart_response: dict, shipment_info: dict
    ) -> None:
        """
        Adds free shipping information to the cart response.
        """
        if shipment_info:
            subtotal = get_cart_response.get("summary", {}).get("subTotal", 0)
            free_shipping_threshold = shipment_info.get("shippingFee", 0)
            deficit = self._get_deficit_for_free_shipping(
                subtotal, free_shipping_threshold
            )
            logging.debug(
                f"Free shipping threshold: {free_shipping_threshold} | Deficit: {deficit}"
            )
            amounts = [free_shipping_threshold, deficit]
            fields_to_format = [
                {"amount": amount, "useRoundingSetting": True} for amount in amounts
            ]

            try:
                formatter = create_or_get_price_formatter_object(self.site_id)
                formatted_prices = formatter.get_bulk_formatted_price(
                    fields_to_format, self.request_headers
                )
                labels = [
                    price["labels"]["localCurrency"] for price in formatted_prices
                ]
            except Exception as e:
                logging.error(f"Price formatting failed for free shipping: {e}")
                labels = ["", ""]

            get_cart_response["freeShippingInfo"] = {
                "freeShippingFrom": free_shipping_threshold,
                "deficitForFreeShipping": deficit,
                "freeShippingFromLabel": labels[0],
                "deficitForFreeShippingLabel": labels[1],
            }

    @staticmethod
    def _get_deficit_for_free_shipping(
        subtotal: float, free_shipping_threshold: float
    ) -> float:
        """
        Returns the positive deficit required to reach free shipping.
        """
        return round(max(0.0, free_shipping_threshold - subtotal), 2)

    def __add_secondary_prices_in_euro(self, get_cart_response_obj):
        if self.site_id in SHOPS_WITH_DUAL_CURRENCY:
            fields_to_format = []
            for article in get_cart_response_obj.get("articles"):
                fields_to_format.append(
                    {
                        "useRoundingSetting": "true",
                        "field": "price",
                        "fieldObj": article,
                        "newField": "priceInEurosLabel",
                    }
                )
                fields_to_format.append(
                    {
                        "useRoundingSetting": "true",
                        "field": "actualPrice",
                        "fieldObj": article,
                        "newField": "actualPriceInEurosLabel",
                    }
                )
                fields_to_format.append(
                    {
                        "useRoundingSetting": "true",
                        "field": "beforePrice",
                        "fieldObj": article,
                        "newField": "beforePriceInEurosLabel",
                    }
                )
                fields_to_format.append(
                    {
                        "useRoundingSetting": "true",
                        "field": "subtotal",
                        "fieldObj": article,
                        "newField": "subtotalInEurosLabel",
                    }
                )
                fields_to_format.append(
                    {
                        "useRoundingSetting": "true",
                        "field": "priceBeforeDiscount",
                        "fieldObj": article["articleBasedVoucher"],
                        "newField": "priceBeforeDiscountInEurosLabel",
                    }
                )
            fields_to_format.append(
                {
                    "useRoundingSetting": "true",
                    "field": "grandTotal",
                    "fieldObj": get_cart_response_obj.get("summary"),
                    "newField": "grandTotalInEurosLabel",
                }
            )
            fields_to_format.append(
                {
                    "useRoundingSetting": "true",
                    "field": "subTotal",
                    "fieldObj": get_cart_response_obj.get("summary"),
                    "newField": "subTotalInEurosLabel",
                }
            )
            create_or_get_price_formatter_object(self.site_id).format_prices(
                fields_to_format, self.request_headers
            )

    def _get_logistic_fee_overlay_text(self, get_cart_response_obj):
        logistic_fees = get_cart_response_obj.get("logisticFee")
        if logistic_fees is not None and logistic_fees.get("feeDetails") is not None:
            base_weight_default = 31.0
            fee_value_default = 2.99
            currency_default = "EUR"
            fee_factor_default = "1"

            fee_details = logistic_fees.get("feeDetails")
            base_weight = self.format_number(
                fee_details.get("baseWeight") or base_weight_default
            )
            fee_factor = fee_details.get("feeFactor") or fee_factor_default
            currency = logistic_fees.get("currency") or currency_default
            fee_value = (
                self.format_number(fee_details.get("feeValue") or fee_value_default)
                + " "
                + str(currency)
            )
            total_weight = logistic_fees.get("totalWeight")
            if total_weight is not None:
                total_weight = self.format_number(logistic_fees.get("totalWeight"))
                number_of_packages = int(fee_factor) + 1
                params = [
                    base_weight,
                    None,
                    fee_value,
                    total_weight,
                    number_of_packages,
                ]
                service_charge_info = (
                    self.translation_handler.translate_message_with_params(
                        self.website, OVERWEIGHT_MESSAGE_KEY, *params
                    )
                )

                link_target, link_text, service_charge_info = self.process_anchor_tag(
                    service_charge_info
                )
                overlay = {
                    "message": service_charge_info,
                    "targetURL": link_target,
                    "linkText": link_text,
                }
                logistic_fees["overlayText"] = overlay

    @staticmethod
    def _default_full_picture_url_in_logistic_fees(get_cart_response_obj):
        logistic_fees = get_cart_response_obj.get("logisticFee")
        if (
            logistic_fees is not None
            and logistic_fees.get("articleDetails") is not None
            and len(logistic_fees.get("articleDetails")) > 0
        ):
            for article_detail in logistic_fees.get("articleDetails"):
                if article_detail.get("fullPictureUrl") is None:
                    article_detail["fullPictureUrl"] = ""

    def process_anchor_tag(self, service_charge_info):
        link_match = re.search(ANCHOR_TAG_REGEX, service_charge_info)
        service_charge_info = re.sub(ANCHOR_TAG_REGEX, "{LINK}", service_charge_info)
        link_target = self.website.base_url() + link_match.group(1)
        link_text = link_match.group(2)
        return link_target, link_text, service_charge_info

    def format_number(self, value: float) -> str | None:
        if not isinstance(value, (int, float)):
            logging.warning(
                f"Invalid logistic fee value produced for formatting - {value}"
            )
            return "0,00"
        return self.format_decimal_by_locale(value, self.website.locale)

    @staticmethod
    def format_decimal_by_locale(value, locale):
        """
        This function utilises format_decimal() method from the Babel package to
        format the value based on the requested locale.
        """
        try:
            return format_decimal(value, locale=locale)
        except (ValueError, TypeError) as e:
            logging.error(f"Invalid logistic fee value: {value} - Error: {e}")
            return "0,00"

    def _process_cart_error_messages(self, get_cart_response_obj: dict) -> None:
        cart_messages = get_cart_response_obj.get(CART_MESSAGE_FIELD)
        for idx, cart_message in enumerate(cart_messages):
            error_message_key = cart_message.get(CART_MESSAGE_KEY)
            error_more_message_key = cart_message.get(CART_MORE_MESSAGE_KEY)
            translation_key = constants.MOBILE_TRANSLATION_PREFIX + error_message_key
            translation_more_key = (
                constants.MOBILE_TRANSLATION_PREFIX + error_more_message_key
                if error_more_message_key
                else None
            )

            if error_message_key in DISPLAY_AS_COUPON_LIST:
                self._map_fod_message_to_discount(cart_message, get_cart_response_obj)
                continue

            if UI_TYPE in cart_message:
                cart_messages[idx]["messageType"] = self._set_message_severity(
                    cart_message
                )
                del cart_message[UI_TYPE]
            if error_message_key in LOYALTY_MESSAGE_TYPE_LIST:
                message, more_message = self._get_translated_message(
                    cart_message, get_cart_response_obj, idx
                )
                cart_messages[idx]["translatedMessage"] = message
                cart_messages[idx]["translatedMoreMessage"] = more_message
            else:
                cart_messages[idx]["translatedMessage"] = (
                    self.translation_handler.translate_message_with_params(
                        self.website,
                        translation_key,
                        *cart_message.get("messageParams", {}),
                    )
                )
                cart_messages[idx]["translatedMoreMessage"] = (
                    self.translation_handler.translate_message_with_params(
                        self.website,
                        translation_more_key,
                        *cart_message.get("messageMoreParams", {}),
                    )
                    if translation_more_key
                    else None
                )

        self._filter_out_coupon_messages(get_cart_response_obj)

    @staticmethod
    def _filter_out_coupon_messages(cart_response: dict) -> None:
        filtered_cart_message = list(
            filter(
                lambda raw_cart_message: raw_cart_message.get(CART_MESSAGE_KEY)
                not in DISPLAY_AS_COUPON_LIST,
                cart_response.get(CART_MESSAGE_FIELD),
            )
        )
        cart_response[CART_MESSAGE_FIELD] = filtered_cart_message

    @staticmethod
    def _map_fod_message_to_discount(cart_message: dict, cart_response: dict) -> None:
        if cart_message["messageKey"] in DISPLAY_AS_COUPON_LIST:
            discounts = cart_response.get("discounts", [])
            for discount in discounts:
                if discount.get("type") == "FirstOrderDiscount":
                    discount["name"] = cart_message.get("localizedMessage")

    @staticmethod
    def _set_message_severity(cart_message: dict) -> str:
        message_type = cart_message.get(UI_TYPE).upper()
        if message_type == "WARNING":
            return "ERROR"
        return message_type

    @staticmethod
    def _get_translated_message(
        cart_message: dict, get_cart_response_obj: dict, idx: int
    ) -> (str, str):
        translated_message = get_cart_response_obj.get(CART_MESSAGE_FIELD)[idx].get(
            "localizedMessage"
        )
        translated_more_message = get_cart_response_obj.get(CART_MESSAGE_FIELD)[
            idx
        ].get("localizedMoreMessage")
        message = translated_message.format(*cart_message.get("messageParams", {}))
        more_message = (
            translated_more_message.format(*cart_message.get("messageMoreParams", {}))
            if translated_more_message
            else None
        )

        return message, more_message

    def _modify_article_type_mapping(self, get_cart_response_obj: dict) -> None:
        if "articles" in get_cart_response_obj:
            articles = get_cart_response_obj["articles"]
            for article in articles:
                if article.get("type") == "FreeSample":
                    article["type"] = "Free"
                elif article.get("type") == "Bonus" and self.x_caller.startswith(
                    "mobile-app-android-"
                ):
                    article["type"] = "BONUS"

    def _create_auto_shipment_url(self):
        return f"{self._create_auto_shipment_base_url()}{CHECKOUT_CART_OFFER}"

    def _get_cart_articles(self, cart_response_json):
        if self._is_abo_selected(cart_response_json):
            selected_articles = cart_response_json["articles"]
            cart_articles_list = [
                {"articleShopId": article["id"], "quantity": article["quantity"]}
                for article in selected_articles
                if article.get("subscriptionSelected", False)
            ]
        else:
            """
            This is done to create the request body in order to retrieve abo minimum order value from the API. Only the
            minimum order value will be picked and rest of the information will be discarded.
            """
            random_article = cart_response_json["articles"][0]
            cart_articles_list = [
                {
                    "articleShopId": random_article["id"],
                    "quantity": random_article["quantity"],
                }
            ]
        return cart_articles_list

    def _add_auto_shipment_info(
        self, get_cart_response: dict, auto_shipment_response: Response
    ) -> None:
        if check_response_with_text(auto_shipment_response):
            auto_shipment_response_json = _convert_to_json(auto_shipment_response)
            self._add_auto_shipment(auto_shipment_response_json, get_cart_response)

        if (
            "cartSubscription" in get_cart_response
            and get_cart_response["cartSubscription"]["interval"]
        ):
            get_cart_response["cartSubscription"]["interval"] = self._days_to_week(
                get_cart_response["cartSubscription"]["interval"]
            )

    def _add_auto_shipment(
        self, auto_shipment_response_json: dict, get_cart_response: dict
    ) -> None:
        get_cart_response[AUTO_SHIPMENT] = {}
        if self._is_abo_applied(get_cart_response):
            get_cart_response[AUTO_SHIPMENT]["shippingFees"] = (
                auto_shipment_response_json["shippingFees"]
            )
            get_cart_response[AUTO_SHIPMENT]["deficitForFreeShipping"] = (
                auto_shipment_response_json["moneyLeftFreeShipping"]
            )
            get_cart_response[AUTO_SHIPMENT]["total"] = auto_shipment_response_json[
                "total"
            ]
            get_cart_response[AUTO_SHIPMENT]["totalDiscount"] = (
                auto_shipment_response_json["totalDiscount"]
            )
            get_cart_response[AUTO_SHIPMENT]["totalProducts"] = (
                self._get_abo_products_count(get_cart_response)
            )
            formatted_deficit_for_abo = self.format_amount(
                self._calculate_deficit_for_abo(auto_shipment_response_json)
            )
            get_cart_response[AUTO_SHIPMENT]["deficitForAbo"] = (
                formatted_deficit_for_abo.get("localCurrency", {}).get("formattedValue")
            )
            get_cart_response[AUTO_SHIPMENT]["deficitForAboLabel"] = (
                formatted_deficit_for_abo.get("labels", {}).get("localCurrency")
            )
            get_cart_response[AUTO_SHIPMENT]["displayFodCoupon"] = (
                self._should_display_fod_coupon(
                    auto_shipment_response_json, get_cart_response
                )
            )
        get_cart_response[AUTO_SHIPMENT]["frequencies"] = (
            self._get_auto_shipment_frequencies()
        )
        get_cart_response[AUTO_SHIPMENT]["minOrderValue"] = auto_shipment_response_json[
            "mov"
        ]
        get_cart_response[AUTO_SHIPMENT]["showTemplate"] = self._evaluate_cart_state(
            auto_shipment_response_json, get_cart_response
        )
        get_cart_response[AUTO_SHIPMENT]["firstOrderDiscountPercent"] = (
            self._map_first_order_discount_percent(get_cart_response)
        )
        auto_shipment_data = get_cart_response["autoShipment"]
        cart_subscription = get_cart_response[CART_SUBSCRIPTION]
        auto_shipment_data["valid"] = cart_subscription["valid"]
        if cart_subscription["interval"]:
            auto_shipment_data["interval"] = self._days_to_week(
                cart_subscription["interval"]
            )
        del get_cart_response["cartSubscription"]

    def _create_auto_shipment_base_url(self):
        return os.getenv("auto_shipment_base_url")

    def _calculate_deficit_for_abo(self, auto_shipment_response: dict) -> int:
        abo_total = sum(
            article["bestPrice"] * article["quantity"]
            for article in auto_shipment_response["cartArticles"]
        )
        abo_mov = auto_shipment_response["mov"]
        return max(0, abo_mov - abo_total)

    def _get_abo_products_count(self, get_cart_response: dict) -> int:
        selected_articles = self._get_articles(get_cart_response)
        return sum(
            1
            for article in selected_articles
            if article.get("subscriptionApplied", False)
        )

    def _evaluate_cart_state(
        self, auto_shipment_response: dict, get_cart_response: dict
    ) -> list:
        """
        Evaluates the current state of the cart to identify the Abo template to be displayed to the customer.
        :param auto_shipment_response, get_cart_response:
        :return: identified abo template
        """
        abo_template = []
        if not self._is_abo_selected(get_cart_response):
            abo_template.append("EMPTY_ABO")
        elif self._is_abo_applied(get_cart_response):
            if (
                self._calculate_deficit_for_abo(auto_shipment_response) == ZERO
                and auto_shipment_response["shippingFees"] == ZERO
            ):
                abo_template.append("GENERAL_ABO")
            elif (
                self._calculate_deficit_for_abo(auto_shipment_response) == ZERO
                and auto_shipment_response["shippingFees"] > ZERO
            ):
                abo_template.append("DEFICIT_FOR_FREE_SHIPPING")
            elif self._calculate_deficit_for_abo(auto_shipment_response) > ZERO:
                abo_template.append("DEFICIT_FOR_ABO")
            if self._calculate_deficit_for_abo(
                auto_shipment_response
            ) == ZERO and self._has_multiple_savings_plan(auto_shipment_response):
                abo_template.append("SAVINGS_NOT_COMBINABLE")

        if self._is_abo_eligible(
            get_cart_response
        ) and self._is_first_order_discount_eligible(get_cart_response):
            if "EMPTY_ABO" in abo_template:
                abo_template[abo_template.index("EMPTY_ABO")] = "EMPTY_ABO_FOD"
            else:
                abo_template.append("FIRST_ORDER_DISCOUNT")

        return abo_template

    def _has_multiple_savings_plan(self, auto_shipment_response: dict) -> bool:
        abo_articles = auto_shipment_response["cartArticles"]
        return any(
            article["originalPrice"] != article["bestPriceWithoutAus"]
            for article in abo_articles
        )

    def _contains_abo_eligible_products(self, get_cart_response: dict) -> bool:
        return any(
            article.get("subscriptionDetails") is not None
            for article in self._get_articles(get_cart_response)
        )

    def _is_abo_selected(self, get_cart_response: dict) -> bool:
        return any(
            article.get("subscriptionSelected", False)
            for article in self._get_articles(get_cart_response)
        )

    def _get_articles(self, get_cart_response: dict) -> dict:
        return get_cart_response.get("articles", [])

    def _is_abo_applied(self, get_cart_response: dict) -> bool:
        return any(
            article.get("subscriptionApplied", False)
            for article in self._get_articles(get_cart_response)
        )

    def _days_to_week(self, interval: int) -> int:
        converted_interval = interval / 7
        return int(converted_interval)

    def _week_to_days(self, interval_in_week: int) -> None:
        abo_interval = json.loads(interval_in_week)
        abo_interval["interval"] *= 7
        self.request.data = json.dumps(abo_interval)

    def _add_payment_method_error(self, cart_response: dict) -> None:
        cart_response[AUTO_SHIPMENT] = {}
        cart_response[AUTO_SHIPMENT]["valid"] = cart_response["cartSubscription"][
            "valid"
        ]
        del cart_response["cartSubscription"]

    def _get_auto_shipment_frequencies(self) -> List[int]:
        """
        Creates auto shipment frequencies for a range from 1 to 17(exclusive).
        :return: auto shipment frequencies
        """
        frequencies = []
        for frequency in range(1, 17):
            frequencies.append(frequency)
        return frequencies

    def format_amount(self, value_to_format: float) -> dict:
        request_body = [{"amount": value_to_format, "useRoundingSetting": "true"}]
        response = create_or_get_price_formatter_object(
            self.site_id
        ).get_bulk_formatted_price(request_body, self.request_headers)

        if response and len(response) > 0 and "labels" in response[0]:
            return response[0]

        return {}

    def _add_modified_price(self, cart_response: dict) -> None:
        articles = self._get_articles(cart_response)
        if articles:
            for article in articles:
                article["modifiedPrice"] = {}
                if self._price_type_not_standard(article):
                    article["modifiedPrice"]["beforePrice"] = (
                        self._get_modified_before_price(article)
                    )
                article["modifiedPrice"]["actualPrice"] = (
                    self._get_modified_actual_price(article)
                )

                if (
                    self.site_id in SHOPS_WITH_DUAL_CURRENCY
                    and article.get("actualPriceInEurosLabel") is not None
                ):
                    article["alternateModifiedPrice"] = {}
                    if self._price_type_not_standard(article):
                        article["alternateModifiedPrice"]["beforePrice"] = (
                            self._get_alternate_before_price(article)
                        )
                    article["alternateModifiedPrice"]["actualPrice"] = (
                        self._get_alternate_actual_price(article)
                    )

    def _price_type_not_standard(self, article):
        return article["priceType"] != "standard"

    def _get_modified_actual_price(self, article: dict) -> dict:
        return {
            "color": GREY if article["priceType"] == "standard" else RED,
            "value": article["actualPrice"],
        }

    def _get_modified_before_price(self, article) -> dict:
        return {
            "color": GREY,
            "value": article["beforePrice"],
        }

    def _get_alternate_actual_price(self, article) -> dict:
        return {
            "color": GREY if article["priceType"] == "standard" else RED,
            "value": article["actualPriceInEurosLabel"],
        }

    def _get_alternate_before_price(self, article) -> dict:
        return {
            "color": GREY,
            "value": article["beforePriceInEurosLabel"],
        }

    @staticmethod
    def _is_fod_applied(cart_response: dict) -> bool:
        discounts = cart_response.get("discounts", [])
        return any(
            discount.get("type") == FIRST_ORDER_DISCOUNT for discount in discounts
        )

    def _is_abo_eligible(self, get_cart_response: dict) -> bool:
        articles = self._get_articles(get_cart_response)
        if articles is None:
            return False

        return any(
            article.get("subscriptionDetails", {}).get("eligible", False)
            for article in articles
            if article.get("subscriptionDetails") is not None
        )

    def _is_first_order_discount_eligible(self, get_cart_response: dict) -> bool:
        if self.site_id >= 100:
            return False

        articles = self._get_articles(get_cart_response)
        if articles is None:
            return False

        return any(
            article.get("subscriptionDetails", {}).get("firstOrderDiscount", False)
            for article in articles
            if article.get("subscriptionDetails") is not None
        )

    def _should_display_fod_coupon(
        self, auto_shipment_response: dict, cart_response: dict
    ) -> bool:
        return (
            self.site_id < 100
            and self._is_fod_applied(cart_response)
            and auto_shipment_response.get("total", 0)
            > float(self.autoshipment_fod_cap)
        )

    def _map_first_order_discount_percent(self, cart_response: dict) -> str | None:
        if self._is_first_order_discount_eligible(cart_response):
            articles = self._get_articles(cart_response)
            for article in articles:
                subscription_details = article.get("subscriptionDetails")
                if (
                    subscription_details is not None
                    and subscription_details.get("percentage") is not None
                ):
                    return negative_discount_label(subscription_details["percentage"])
            return "0%"
