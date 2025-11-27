import os
import json
from flask import Response
from boto3.dynamodb.conditions import Key
from typing import Optional
from main.common.common_util import (
    handle_and_log_exception,
    generate_compound_key,
    convert_decimals,
)
from main.common.response_util import (
    check_response_with_data,
    check_response_with_text,
    check_response_with_text_and_convert_json,
)
from main.common.request_util import get_customer_id_via_auth_header, get_access_token
from main.common.request_util import create_correlation_id
from main.common.dynmo_db_client import DynamoDbClient
from main.common.translation_s3_handler import TranslationS3Handler
from main.common.parallelize import execute_parallel
from main.common.request import Request
from main.constants import (
    REQUEST_TIMEOUT,
    HASH_SEPARATOR,
    BONUS_ARTICLES_QUERY_LIMIT,
    BONUS_ARTICLES_PARTITION_KEY,
    BONUS_ARTICLES_GSI_PARTITION_KEY,
    BONUS_ARTICLES_GSI_INDEX_NAME,
    ARTICLE_TYPE_BONUS,
    PROD_REFERER_PREFIX,
    DEFAULT_REFERER_PREFIX,
    PROD_STAGE,
    MEMBERSHIP_BASIC,
    MEMBERSHIP_PREMIUM,
    MEMBERSHIP_SP_MIGRATION,
    DEFAULT_BALANCE,
    HEADER_X_AMZN_OIDC_ACCESSTOKEN,
    HEADER_X_TRACE_ID,
    HEADER_REFERER,
    RESULT_KEY_CUSTOMER_BALANCE,
    RESULT_KEY_ZOO_CLUB_INFO,
    BONUS_ARTICLES_LSI_INDEX_NAME,
    ZOOPOINT_ARTICLEID_KEY,
)
from main.loyalty_api.loyalty_response_models import (
    BonusPointsResponse,
    BonusPointsPayload,
    CustomerBalance,
    Article,
    ZooClubInfo,
)
from main.common.logging_util import get_json_logger
from main.loyalty_api.get_zoopoints_label import get_zoopoints_label
from main.cart_api.cart_api_v2 import CartV2ApiHandler
from main.fetch_and_save_category_job.sites import SITES_LOCALE_MAP

logger = get_json_logger()
translation_handler = TranslationS3Handler()


class LoyaltyApiHandler:
    """
    Handler for Loyalty API operations such as fetching customer data
    and interacting with the bonus articles DynamoDB table.
    """

    def __init__(
        self,
        stage,
        token,
        site_id,
        language,
        sid,
        version="v1",
        request_args=None,
        request_headers=None,
    ):
        """
        Initializes LoyaltyApiHandler.

        Args:
            stage (str): Environment stage (dev/test/prod).
            token (str): JWT token for the user.
            site_id (str): Site identifier.
            language (str): Language code.
            sid (str): Session or cart identifier.
            request_args (dict, optional): Query params from request.
            request_headers (dict, optional): Headers from request.
        """
        self.stage = stage
        self.token = token
        self.sid = sid
        self.site_id = site_id
        self.language = language
        self.version = version
        self.request_args = request_args or {}
        self.request_headers = request_headers or {}
        self.customer_id = get_customer_id_via_auth_header(self.request_headers)
        if not self.customer_id:
            self.request_headers["x-customer-id"] = self.customer_id
        self.request_headers["X-Site-ID"] = str(site_id)
        self.request_headers["X-Shop-Channel"] = "APP"
        self.x_caller = str(self.request_headers.get("X-Original-Caller", ""))

        table_name = os.environ.get("bonus_articles_table_name")
        self.db_client = DynamoDbClient(f"{table_name}-{stage}")
        logger.debug(f"Using DynamoDB table: {table_name}-{stage}")

    def create_loyalty_management_base_url(self) -> str | None:
        url = os.environ.get("loyalty_management_api_url")
        if not url:
            raise ValueError(
                "Loyalty management base URL is not set in environment variables"
            )
        return url

    def _get_shop_domain(self) -> str:
        """Return the current shop domain for Referer header."""
        site_info = SITES_LOCALE_MAP.get(self.site_id, [])
        return site_info[0][2] if site_info else "zooplus.com"

    def _get_customer_balance_path(self) -> str:
        """
        Returns the relative API path for the customer balance endpoint.
        """
        return "v1/memberships/customer/overview"

    def _get_bonus_points_endpoint(self, path: str | None = None) -> str:
        """
        Returns the full URL for the Zoopoints API.

        Args:
            path (str, optional): Relative API path. Defaults to customer balance endpoint.

        Returns:
            str: Full API URL
        """
        base_url = self.create_loyalty_management_base_url()
        final_path = path or self._get_customer_balance_path()
        return f"{base_url.rstrip('/')}/{final_path.lstrip('/')}"

    @handle_and_log_exception
    def _query_bonus_articles(self, site_id, language, pet_type="ALL_PETS") -> list:
        """
        Queries the DynamoDB bonus articles table for articles based on site ID, language, and pet type.

        Behavior:
        - If `pet_type` is "ALL_PETS", queries the Global Secondary Index (GSI) to retrieve
        all articles for the given site and language.
        - If a specific `pet_type` is provided, queries the Local Secondary Index (LSI) to retrieve
        articles for that pet type. Since LSI requires a sort key condition, a simple
        `.gt("0")` condition is used on the `zoo_points#article_id` sort key to satisfy
        DynamoDB requirements.

        Args:
            site_id (int): Numeric identifier of the site (e.g., 1, 2, 25).
            language (str): Language code (e.g., 'en', 'de').
            pet_type (str, optional): Pet type filter. Defaults to "ALL_PETS".

        Returns:
            list: A list of bonus article items (dicts) returned from DynamoDB.
                Returns an empty list if the query fails or no items are found.

        Notes:
            - For LSI queries, `ConsistentRead=True` is used to ensure strong consistency.
            - The query is limited to the first 10 items by `Limit=10`.
        """
        try:
            if pet_type == "ALL_PETS":
                response = self.db_client.query(
                    IndexName=BONUS_ARTICLES_GSI_INDEX_NAME,
                    KeyConditionExpression=Key(BONUS_ARTICLES_GSI_PARTITION_KEY).eq(
                        generate_compound_key(
                            site_id, language, separator=HASH_SEPARATOR
                        )
                    ),
                    Limit=BONUS_ARTICLES_QUERY_LIMIT,
                )
            else:
                response = self.db_client.query(
                    IndexName=BONUS_ARTICLES_LSI_INDEX_NAME,
                    KeyConditionExpression=(
                        Key(BONUS_ARTICLES_PARTITION_KEY).eq(
                            generate_compound_key(
                                site_id, language, pet_type, separator=HASH_SEPARATOR
                            )
                        )
                        & Key(ZOOPOINT_ARTICLEID_KEY).gt("0")
                    ),
                    Limit=BONUS_ARTICLES_QUERY_LIMIT,
                    ConsistentRead=True,
                )
        except Exception as e:
            logger.warning(
                f"DynamoDB query failed for site_id={site_id}, language={language}, pet_type={pet_type}: {str(e)}"
            )
            return []
        if not response or not isinstance(response, dict):
            return []
        return response.get("Items", [])

    @handle_and_log_exception
    def get_bonus_articles(self) -> Response:
        """
        Handles the request to retrieve bonus articles and customer bonus points.

        This method:
            - Retrieves the `petType` from the request args (defaults to "ALL_PETS").
            - Calls the customer bonus points API and handles failure gracefully.
            - Queries bonus articles from DynamoDB and extracts metadata.
            - Adds `petType` to each article’s metadata.
            - Converts decimal fields to int/float.
            - Validates and serializes article metadata using Pydantic.
            - Constructs the response with:
                - Bonus points payload (fallbacks applied if API fails)
                - Zoopoints label
                - Article list
                - ZooClub premium info
            - Returns a Flask `Response` object with a JSON payload.

            Returns:
                Response: A Flask JSON response containing the full loyalty data structure with
                        bonus points, articles, zoopoints label, and ZooClub info.

            Raises:
                Any exception is caught and handled by the `@handle_and_log_exception` decorator.
        """
        pet_type = self.request_args.get("petType") or "ALL_PETS"

        tasks = [
            self._get_customer_balance,
            lambda: self._query_bonus_articles(self.site_id, self.language, pet_type),
            self._get_cart_bonus_points,
        ]

        results = list(execute_parallel(*tasks, max_threads=len(tasks)))
        customer_balance: Optional[CustomerBalance] = None
        zoo_club_info: Optional[ZooClubInfo] = None

        if len(results) > 0 and results[0]:
            customer_balance = results[0].get(RESULT_KEY_CUSTOMER_BALANCE)
            zoo_club_info = results[0].get(RESULT_KEY_ZOO_CLUB_INFO)

        items = results[1] if len(results) >= 2 else []
        items = convert_decimals(items or [])

        cart_data = (
            results[2]
            if len(results) > 2
            else {"total_bonus_points": 0, "quantities": {}}
        )
        cart_bonus_quantities = cart_data.get("quantities", {})

        articles = []
        for item in items:
            metadata = json.loads(item.get("article_metadata", "{}"))
            if metadata:
                metadata["petType"] = item.get("pet_type")
                metadata["quantity"] = cart_bonus_quantities.get(
                    metadata.get("articleId"), 0
                )
                metadata["points"] = item.get("zoo_points")
                articles.append(metadata)

        pydantic_articles = [Article(**article) for article in articles]
        zoopoints_label = get_zoopoints_label(self.language, self.site_id)

        bonus_points_payload = BonusPointsPayload(
            customerBalance=customer_balance if customer_balance else CustomerBalance()
        )

        response_model = BonusPointsResponse(
            bonusPoints=bonus_points_payload,
            zoopointsLabel=zoopoints_label,
            articles=pydantic_articles,
            zooClub=zoo_club_info
            if zoo_club_info
            else ZooClubInfo(isZooClubPremiumMember=False),
        )

        return Response(
            response_model.model_dump_json(exclude_none=False),
            status=200,
            mimetype="application/json; charset=utf-8",
        )

    @handle_and_log_exception
    def _get_cart_bonus_points(self) -> dict:
        """
        Returns total bonus points in cart and per-article quantity mapping.

        Returns:
            dict: {
                "total_bonus_points": int,  # total bonus points from cart['bonusPoints']
                "quantities": {articleID: quantity, ...}  # per-article quantities
            }
        """
        cart_sid = self.sid
        if not cart_sid:
            return {"total_bonus_points": 0, "quantities": {}}

        access_token = get_access_token(self.request_headers)
        if not access_token:
            logger.warning("Access token missing in request headers")
            return {"total_bonus_points": 0, "quantities": {}}

        handler = CartV2ApiHandler(
            translation_handler,
            self.stage,
            self.site_id,
            access_token,
            cart_sid,
            request_headers=self.request_headers,
        )

        response = handler.get_cart()
        if not check_response_with_data(response):
            return {"total_bonus_points": 0, "quantities": {}}

        cart_data = json.loads(response.get_data(as_text=True))
        if not cart_data:
            return {"total_bonus_points": 0, "quantities": {}}

        total_bonus_points = int(cart_data.get("bonusPoints", 0))

        cart_articles = []
        if "articles" in cart_data:
            cart_articles = cart_data.get("articles", [])
        elif "shipments" in cart_data:
            for shipment in cart_data.get("shipments", []):
                cart_articles.extend(shipment.get("articles", []))

        bonus_article_quantities = {}
        for article in cart_articles:
            if str(article.get("type", "")).upper() == ARTICLE_TYPE_BONUS:
                article_id = article.get("id")
                if article_id is not None:
                    bonus_article_quantities[article_id] = article.get("quantity", 0)

        logger.debug(
            f"Cart total bonus points: {total_bonus_points}, quantities: {bonus_article_quantities}"
        )

        return {
            "total_bonus_points": total_bonus_points,
            "quantities": bonus_article_quantities,
        }

    @handle_and_log_exception
    def _get_customer_balance(self) -> Optional[dict]:
        """
        Fetches the customer's balance and ZooClub membership from the Zoopoints API.
        Returns dict: {"customer_balance": CustomerBalance, "zoo_club_info": ZooClubInfo}
        """

        url = self._get_bonus_points_endpoint()
        referer_prefix = (
            PROD_REFERER_PREFIX
            if self.stage.lower() == PROD_STAGE
            else DEFAULT_REFERER_PREFIX
        )
        headers = {
            HEADER_X_AMZN_OIDC_ACCESSTOKEN: self.token,
            HEADER_X_TRACE_ID: create_correlation_id(self.request_headers),
            HEADER_REFERER: f"{referer_prefix}{self._get_shop_domain()}",
        }

        proxy = Request(
            url=url,
            request_headers=headers,
            request_method="GET",
            timeout=REQUEST_TIMEOUT,
            cache_enabled=False,
        )

        response = proxy.request()

        if not check_response_with_text(response):
            logger.warning(
                f"Zoopoints API call failed for site_id={self.site_id}, "
                f"language={self.language}, "
                f"status_code={getattr(response, 'status_code', 'N/A')}, "
                f"content={getattr(response, 'content', 'N/A')}"
            )
            return None

        resp_json = check_response_with_text_and_convert_json(response) or {}

        customer_balance_data = resp_json.get("customerBalance", {})
        loyalty_info = resp_json.get("customerInfo", {}).get("loyaltyLevel", {})
        membership_type = loyalty_info.get("type", MEMBERSHIP_BASIC)

        cart_data = self._get_cart_bonus_points()
        cart_total_bonus = cart_data.get("total_bonus_points", 0)
        balance_active = max(
            customer_balance_data.get("balanceActive", DEFAULT_BALANCE)
            - cart_total_bonus,
            0,
        )
        logger.debug(f"Adjusted balanceActive after deduction: {balance_active}")

        customer_balance = CustomerBalance(
            balanceActive=balance_active,
            expiringBalance=customer_balance_data.get(
                "expiringBalance", DEFAULT_BALANCE
            ),
        )

        zoo_club_info = ZooClubInfo(
            isZooClubPremiumMember=membership_type
            in (MEMBERSHIP_PREMIUM, MEMBERSHIP_SP_MIGRATION),
        )

        return {
            "customer_balance": customer_balance,
            "zoo_club_info": zoo_club_info,
        }
