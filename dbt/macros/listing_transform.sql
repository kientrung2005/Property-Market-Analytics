{% macro listing_functions() %}
CREATE SCHEMA IF NOT EXISTS {{ adapter.quote(target.schema) }};

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_numeric(value text)
        RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE result numeric;
        BEGIN
            result := value::numeric;
            IF result::text IN ('NaN', 'Infinity', '-Infinity') THEN
                RETURN NULL;
            END IF;
            RETURN result;
        EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
            RETURN NULL;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.display_number(value text, grouped boolean)
        RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE content text := value;
        BEGIN
            IF content ~ '[.]' AND content ~ ',' THEN
                IF content ~ '^[0-9]{1,3}([.][0-9]{3})+,[0-9]+$' THEN
                    content := replace(replace(content, '.', ''), ',', '.');
                ELSIF content ~ '^[0-9]{1,3}(,[0-9]{3})+[.][0-9]+$' THEN
                    content := replace(content, ',', '');
                ELSE RETURN NULL; END IF;
            ELSIF (grouped OR regexp_count(content, '[.,]') > 1)
                AND content ~ '^([0-9]{1,3}([.][0-9]{3})+|[0-9]{1,3}(,[0-9]{3})+)$' THEN
                content := regexp_replace(content, '[.,]', '', 'g');
            ELSE content := replace(content, ',', '.'); END IF;
            RETURN {{ adapter.quote(target.schema) }}.try_numeric(content);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.area_evidence(value text)
        RETURNS numeric[] LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text; remaining text; prefix text; matches text[]; amount numeric;
            position integer; consumed integer := 0; candidates numeric[] := ARRAY[]::numeric[];
        BEGIN
            IF value IS NULL THEN RETURN candidates; END IF;
            content := lower(regexp_replace(replace(replace(normalize(value, NFC), '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g'));
            IF content ~ '[0-9]+([.,][0-9]+)*[[:space:]]*(m[[:space:]]*(²|2)|mét[[:space:]]+vuông|ha|hecta)?[[:space:]]*([-–—/]|đến|tới|hoặc)[[:space:]]*[0-9]+([.,][0-9]+)*[[:space:]]*(m[[:space:]]*(²|2)|mét[[:space:]]+vuông|ha|hecta)(?=[^[:alpha:]0-9]|$)'
            THEN RETURN NULL; END IF;
            content := regexp_replace(content,
                '[0-9]+([.,][0-9]+)*[[:blank:]]*m?[[:blank:]]*[x×*][[:blank:]]*[0-9]+([.,][0-9]+)*[[:blank:]]*m[[:blank:]]*(²|2|\^[[:blank:]]*2)?(?=[^[:alpha:]0-9]|$)', ' ', 'g');
            remaining := content;
            LOOP
                matches := regexp_match(remaining,
                    '((^|[^[:alnum:].,/×*-])([0-9]+(?:[.,][0-9]+)*)[[:space:]]*(m[[:space:]]*(?:²|2|\^[[:space:]]*2)|mét[[:space:]]+vuông|hecta(?:re)?|héc[[:space:]-]*ta|ha))(?=[^[:alpha:]0-9]|$)');
                EXIT WHEN matches IS NULL;
                position := strpos(remaining, matches[1]);
                prefix := left(content, consumed + position - 1 + length(matches[2]));
                consumed := consumed + position - 1 + length(matches[1]);
                remaining := substring(content from consumed + 1);
                IF prefix ~ '(gần[[:space:]]+[[:alpha:]]|cách|đối diện|công viên|hồ bơi|tiện ích)[^,;.!?\n]{0,50}$' THEN CONTINUE; END IF;
                amount := {{ adapter.quote(target.schema) }}.display_number(matches[3], matches[4] ~ '^(m|mét)');
                IF amount > 0 THEN
                    IF matches[4] ~ '^(ha|hecta|héc)' THEN amount := amount * 10000; END IF;
                    candidates := array_append(candidates, amount);
                END IF;
            END LOOP;
            RETURN ARRAY(SELECT DISTINCT n FROM unnest(candidates) AS n ORDER BY n);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.price_evidence(value text, transaction text, labelled boolean)
        RETURNS numeric[] LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text; remaining text; matches text[]; prefix text; suffix text;
            position integer; consumed integer := 0; amount numeric; multiplier numeric;
            candidates numeric[] := ARRAY[]::numeric[]; extra text[]; extra_amount numeric;
        BEGIN
            IF value IS NULL THEN RETURN candidates; END IF;
            content := lower(regexp_replace(replace(replace(normalize(value, NFC), '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g'));
            content := regexp_replace(content, '([0-9])[[:space:]]*(tỷ|tỉ|ty)[[:space:]]*[đd](ồng)?(?=[^[:alnum:]]|$)', '\1 tỷ', 'g');
            content := regexp_replace(content, '([0-9])[[:space:]]*(tỉ|ty)(?=[^[:alpha:]]|$)', '\1 tỷ', 'g');
            content := regexp_replace(content, '([0-9])[[:space:]]*tr(?=[^[:alpha:]]|$)', '\1 triệu', 'g');
            content := regexp_replace(content, '\m(tỷ|tỉ|triệu|nghìn|ngàn)[[:space:]]*đ(ồng)?(?=[^[:alnum:]]|$)', '\1', 'g');
            content := regexp_replace(content, '([^0-9]),([0-9])', '\1, \2', 'g');
            content := regexp_replace(content,
                '(^|[^[:alnum:].,])([0-9]+)[[:blank:]]*(tỷ|triệu)[[:blank:]]*([0-9]{1,3})(?=[^[:alnum:].,]|$)(?![[:blank:]]*(tỷ|triệu|nghìn|ngàn|m2|m²|ha|phòng|pn|wc|tầng|lầu|tháng|năm|ngày|tuần|mặt|hầm|chỗ)\M)',
                '\1\2.\4 \3', 'g');
            remaining := content;
            LOOP
                matches := regexp_match(remaining,
                    '(^|[^[:alnum:].,])(([0-9]+(?:[.,][0-9]+)*)[[:space:]]*(tỷ|tỉ|triệu|nghìn|ngàn|đồng|vnd|đ)(?:[[:space:]]*đ(?:ồng)?)?)(?=[^[:alnum:]]|$)');
                EXIT WHEN matches IS NULL;
                position := strpos(remaining, matches[1] || matches[2]);
                prefix := left(content, consumed + position - 1 + length(matches[1]));
                consumed := consumed + position - 1 + length(matches[1] || matches[2]);
                remaining := substring(content from consumed + 1);
                extra_amount := 0;
                extra := regexp_match(remaining, '^([[:blank:]]*([0-9]+(?:[.,][0-9]+)*)[[:blank:]]*(triệu|nghìn|ngàn))(?=[^[:alnum:]]|$)');
                IF extra IS NOT NULL AND (
                    matches[4] IN ('tỷ', 'tỉ') AND extra[3] = 'triệu'
                    OR matches[4] = 'triệu' AND extra[3] IN ('nghìn', 'ngàn')
                ) THEN
                    extra_amount := {{ adapter.quote(target.schema) }}.display_number(extra[2], false)
                        * CASE extra[3] WHEN 'triệu' THEN 1000000 ELSE 1000 END;
                    consumed := consumed + length(extra[1]);
                    remaining := substring(content from consumed + 1);
                END IF;
                suffix := remaining;
                IF transaction = 'rent' THEN
                    suffix := regexp_replace(suffix, '^[[:space:]]*/[[:space:]]*(1[[:space:]]*)?(tháng|th)\M', '', 'i');
                END IF;
                IF suffix ~ '^[[:space:]]*(/|[-–—]|đến\M|tới\M|mỗi\M|trên\M|m[²2]|m\^2)'
                    OR suffix ~ '^[[:space:]]*[(]?[[:space:]]*((usd|eur|aud|cad|sgd|jpy|krw|đô|dollars?)\M|[$€£¥])'
                    OR prefix ~ '\m(usd|eur|aud|cad|sgd|jpy|krw|đô|dollars?)[[:space:])]*$|[$€£¥][[:space:])]*$'
                    OR (suffix ~ '^[[:space:]]*[0-9]' AND suffix !~ '^[[:space:]]*[0-9]+([.,][0-9]+)*[[:space:]]*m[[:space:]]*(²|2|\^[[:space:]]*2)(?=[^[:alnum:]]|$)')
                    OR prefix ~ '([-–—]|\mđến|\mtới)[[:space:]]*$'
                    OR prefix ~ '\m(từ|khoảng|trên|dưới|hơn|gần|nhỉnh|tầm)[[:space:]]*$'
                    OR prefix ~ '(giảm|chiết khấu|nội thất|đặt cọc|dòng tiền|thu nhập|doanh thu|lợi nhuận|tặng|vay|trả trước|trả góp)[^,;.!?\n]{0,40}$'
                    OR prefix ~ '(tỷ|tỉ|triệu|nghìn|ngàn)[[:space:]]+$'
                THEN CONTINUE; END IF;
                IF labelled AND prefix !~ '(giá([[:space:]]+(bán|thuê))?|bán|cho thuê)[[:space:]]*((chỉ|còn|là|với)[[:space:]]*)*[:=]?[[:space:]]*$'
                THEN CONTINUE; END IF;
                multiplier := CASE matches[4] WHEN 'tỷ' THEN 1000000000 WHEN 'tỉ' THEN 1000000000
                    WHEN 'triệu' THEN 1000000 WHEN 'nghìn' THEN 1000 WHEN 'ngàn' THEN 1000 ELSE 1 END;
                amount := {{ adapter.quote(target.schema) }}.display_number(matches[3], multiplier = 1) * multiplier + extra_amount;
                IF amount > 0 AND amount = trunc(amount) THEN candidates := array_append(candidates, amount); END IF;
            END LOOP;
            RETURN ARRAY(SELECT DISTINCT n FROM unnest(candidates) AS n ORDER BY n);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.area_price_evidence(value text, transaction text)
        RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text; remaining text; prefix text; suffix text; quote text[];
            position integer; consumed integer := 0; amounts numeric[];
            result jsonb := '[]'::jsonb;
        BEGIN
            content := lower(normalize(coalesce(value, ''), NFC));
            remaining := content;
            LOOP
                quote := regexp_match(remaining,
                    '(([0-9]+(?:[.,][0-9]+)*)[[:blank:]]*(tỷ|tỉ|triệu|tr|nghìn|ngàn|k|đồng|vnd|đ)(?:[[:blank:]]*đ(?:ồng)?)?[[:blank:]]*/[[:blank:]]*(m[[:blank:]]*(?:²|2|\^[[:blank:]]*2)|ha))(?=[^[:alnum:]]|$)');
                EXIT WHEN quote IS NULL;
                position := strpos(remaining, quote[1]);
                prefix := left(content, consumed + position - 1);
                consumed := consumed + position - 1 + length(quote[1]);
                remaining := substring(content from consumed + 1);
                suffix := remaining;
                IF transaction = 'rent' THEN
                    IF suffix !~ '^[[:blank:]]*/[[:blank:]]*(1[[:blank:]]*)?(tháng|th)\M'
                    THEN CONTINUE; END IF;
                    suffix := regexp_replace(suffix, '^[[:blank:]]*/[[:blank:]]*(1[[:blank:]]*)?(tháng|th)\M', '');
                END IF;
                IF prefix ~ '(phí|quản lý|dịch vụ|nội thất|đặt cọc|vay|doanh thu|thu nhập|giá thị trường|giá tham khảo)[^,;.!?\n]{0,50}$'
                    OR prefix ~ '\m(từ|khoảng|trên|dưới|hơn|gần|nhỉnh|tầm)[[:blank:]]*$'
                    OR prefix ~ '([0-9.,]|[-–—])[[:blank:]]*$'
                    OR suffix ~ '^[[:blank:]]*[(]?[[:blank:]]*((usd|eur|aud|cad|sgd|jpy|krw|đô|dollars?)\M|[$€£¥])'
                    OR suffix ~ '^[[:blank:]]*(/|[-–—][[:blank:]]*[0-9]|đến\M|tới\M|trở[[:blank:]]+(lên|xuống)\M)'
                THEN CONTINUE; END IF;
                amounts := {{ adapter.quote(target.schema) }}.price_evidence(
                    quote[2] || ' ' || case when quote[3] = 'k' then 'nghìn' else quote[3] end,
                    transaction, false);
                IF cardinality(amounts) = 1 THEN
                    result := result || jsonb_build_array(jsonb_build_object(
                        'rate', amounts[1], 'unit_area', case when quote[4] = 'ha' then 10000 else 1 end));
                END IF;
            END LOOP;
            RETURN result;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.listing_value_review(
            price numeric, area numeric, transaction text, title text, description text, review_unit_price boolean)
        RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            candidates numeric[]; matches numeric[]; title_areas numeric[]; description_areas numeric[];
            content text; rates jsonb; rate numeric; unit_area numeric; total numeric;
            price_error text; area_error text;
            result_price numeric := price; result_area numeric := area;
        BEGIN
            IF area IS NULL THEN
                content := lower(normalize(coalesce(title, '') || E'\n' || coalesce(description, ''), NFC));
                title_areas := {{ adapter.quote(target.schema) }}.area_evidence(title);
                description_areas := {{ adapter.quote(target.schema) }}.area_evidence(description);
                SELECT array_agg(DISTINCT n) INTO candidates FROM unnest(title_areas || description_areas) AS n;
                IF title_areas IS NOT NULL AND description_areas IS NOT NULL
                    AND cardinality(candidates) = 1 AND candidates[1] BETWEEN 1 AND 1000000
                    AND (cardinality(title_areas) = 1 OR content ~ '\m(diện tích([[:space:]]+(đất|công nhận))?|dt([[:space:]]+(đất|cn))?|sổ[[:space:]]+cn|cn[[:space:]]+đủ)[[:space:]:=]+[0-9]+([.,][0-9]+)*[[:space:]]*(m[²2]|ha)(?=[^[:alnum:]]|$)')
                    AND content !~ '\m(từ|khoảng|hơn|gần|trên|dưới|tầm|xấp xỉ)[[:space:]]+[0-9]+([.,][0-9]+)*[[:space:]]*(m[²2]|ha|hecta)(?=[^[:alnum:]]|$)'
                    AND content !~ '(m[²2]|ha|hecta)[[:space:]]+trở[[:space:]]+(lên|xuống)\M'
                    AND content !~ '[0-9][[:space:]]*(hec|hecta|héc)[0-9]'
                    AND content !~ '[~≈][[:space:]]*[0-9]'
                    AND content !~ '\m(sổ|diện tích|dt|dtsd|sử dụng|xây dựng|thổ cư)[^,;.!?\n]{0,25}[0-9]+([.,][0-9]+)*[[:space:]]*m\M(?![[:space:]]*[²2])'
                    AND content !~ '\m(dtsd|diện tích (sàn|sử dụng|xây dựng))\M'
                    AND content !~ 'm[²2][[:space:]]*/[[:space:]]*(tầng|sàn)\M'
                    AND content !~ '\m(quy mô|dự án|khu đô thị|khuôn viên)[^;.!?\n]{0,40}[0-9]+([.,][0-9]+)*[[:space:]]*(m[²2]|ha|hecta)(?=[^[:alnum:]]|$)'
                THEN result_area := candidates[1]; END IF;
            END IF;
            IF price IS NULL THEN
                content := lower(normalize(coalesce(title, '') || E'\n' || coalesce(description, ''), NFC));
                SELECT array_agg(DISTINCT n) INTO candidates FROM unnest(
                    {{ adapter.quote(target.schema) }}.price_evidence(title, transaction, true)
                    || {{ adapter.quote(target.schema) }}.price_evidence(description, transaction, true)) AS n
                WHERE (transaction = 'sale' AND n BETWEEN 100000 AND 100000000000000)
                    OR (transaction = 'rent' AND n BETWEEN 10000 AND 100000000000);
                IF cardinality(candidates) = 1 THEN
                    SELECT array_agg(DISTINCT n) INTO matches FROM unnest(
                        {{ adapter.quote(target.schema) }}.price_evidence(title, transaction, false)
                        || {{ adapter.quote(target.schema) }}.price_evidence(description, transaction, false)) AS n;
                    IF matches IS DISTINCT FROM candidates THEN candidates := NULL; END IF;
                END IF;
                IF transaction = 'rent' AND cardinality(candidates) = 1 THEN
                    SELECT array_agg(DISTINCT n) INTO matches
                    FROM regexp_matches(content,
                        '((?:giá(?:[[:space:]]+thuê)?|cho thuê)[[:space:]]*(?:(?:chỉ|còn|là)[[:space:]]*)*[:=]?[[:space:]]*[0-9]+(?:[.,][0-9]+)*[[:space:]]*(?:triệu|tr|nghìn|ngàn|đồng|vnd|đ)[[:space:]]*/[[:space:]]*(?:tháng|th)\M)', 'g') AS q(quote)
                    CROSS JOIN LATERAL unnest({{ adapter.quote(target.schema) }}.price_evidence(q.quote[1], transaction, true)) AS n;
                    IF matches IS DISTINCT FROM candidates THEN candidates := NULL; END IF;
                END IF;
                IF cardinality(candidates) = 1
                    AND content !~ '\m(tỷ|tỉ|triệu|tr|đồng|vnd|đ)[[:space:]]+trở[[:space:]]+(lên|xuống)\M'
                THEN result_price := candidates[1]; END IF;
            END IF;
            IF (transaction = 'sale' AND (price BETWEEN 0.01 AND 99999.99 OR price > 100000000000000))
                OR (transaction = 'rent' AND (price BETWEEN 0.01 AND 9999.99 OR price > 100000000000)) THEN
                SELECT array_agg(DISTINCT n) INTO candidates FROM unnest(
                    {{ adapter.quote(target.schema) }}.price_evidence(title, transaction, false)
                    || {{ adapter.quote(target.schema) }}.price_evidence(description, transaction, true)) AS n
                WHERE (transaction = 'sale' AND n BETWEEN 100000 AND 100000000000000)
                    OR (transaction = 'rent' AND n BETWEEN 10000 AND 100000000000);
                IF cardinality(candidates) = 1 AND (
                    EXISTS (SELECT 1 FROM generate_series(3, 9) AS exponent
                        WHERE price = candidates[1] * power(10::numeric, exponent)
                            OR candidates[1] = price * power(10::numeric, exponent))
                    OR transaction = 'rent' AND area > 1 AND price = candidates[1] * area
                ) THEN result_price := candidates[1];
                ELSE price_error := 'UNCONFIRMED_PRICE'; END IF;
            END IF;
            IF area > 1000000 OR area > 0 AND area < 1 THEN
                title_areas := {{ adapter.quote(target.schema) }}.area_evidence(title);
                description_areas := {{ adapter.quote(target.schema) }}.area_evidence(description);
                SELECT array_agg(DISTINCT n) INTO candidates FROM unnest(
                    title_areas || description_areas) AS n;
                SELECT array_agg(DISTINCT n) INTO matches FROM unnest(candidates) AS n
                WHERE EXISTS (SELECT 1 FROM generate_series(1, 6) AS exponent WHERE area = n * power(10::numeric, exponent));
                IF title_areas IS NULL OR description_areas IS NULL THEN area_error := 'UNCONFIRMED_AREA';
                ELSIF cardinality(title_areas) = 1 AND cardinality(description_areas) = 1
                    AND title_areas[1] <> description_areas[1]
                    AND lower(normalize(description, NFC)) ~ '\m(diện tích([[:space:]]+(đất|công nhận))?|dt)[[:space:]:=]+[0-9]+([.,][0-9]+)*[[:space:]]*(m[²2]|ha|hecta)(?=[^[:alnum:]]|$)'
                THEN area_error := 'UNCONFIRMED_AREA';
                ELSIF area = ANY(candidates) THEN NULL;
                ELSIF cardinality(matches) = 1 THEN result_area := matches[1];
                ELSIF area = price AND cardinality(candidates) = 1 THEN result_area := candidates[1];
                ELSE area_error := 'UNCONFIRMED_AREA'; END IF;
            END IF;
            IF review_unit_price AND price > 0 AND result_area > 1 THEN
                SELECT jsonb_agg(DISTINCT q) INTO rates FROM jsonb_array_elements(
                    {{ adapter.quote(target.schema) }}.area_price_evidence(title, transaction)
                    || {{ adapter.quote(target.schema) }}.area_price_evidence(description, transaction)) AS q;
                IF jsonb_array_length(rates) = 1 THEN
                    rate := (rates -> 0 ->> 'rate')::numeric;
                    unit_area := (rates -> 0 ->> 'unit_area')::numeric;
                    IF price = rate AND result_area <> unit_area THEN
                        title_areas := {{ adapter.quote(target.schema) }}.area_evidence(title);
                        description_areas := {{ adapter.quote(target.schema) }}.area_evidence(description);
                        SELECT array_agg(DISTINCT n) INTO candidates FROM unnest(title_areas || description_areas) AS n;
                        total := rate * result_area / unit_area;
                        SELECT array_agg(DISTINCT n) INTO matches FROM unnest(
                            {{ adapter.quote(target.schema) }}.price_evidence(title, transaction, true)
                            || {{ adapter.quote(target.schema) }}.price_evidence(description, transaction, true)) AS n;
                        IF title_areas IS NOT NULL AND description_areas IS NOT NULL
                            AND cardinality(candidates) = 1 AND candidates[1] = result_area
                            AND (matches IS NULL OR matches = ARRAY[total])
                            AND ((transaction = 'sale' AND total BETWEEN 100000 AND 100000000000000)
                                OR (transaction = 'rent' AND total BETWEEN 10000 AND 100000000000))
                        THEN result_price := total; price_error := NULL;
                        ELSE price_error := 'UNCONFIRMED_PRICE'; END IF;
                    END IF;
                ELSIF jsonb_array_length(rates) > 1 AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(rates) AS q
                    WHERE (q ->> 'rate')::numeric = price AND (q ->> 'unit_area')::numeric <> result_area
                ) THEN price_error := 'UNCONFIRMED_PRICE';
                END IF;
            END IF;
            RETURN jsonb_build_object('price', result_price, 'area', result_area, 'price_error', price_error, 'area_error', area_error);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.listing_value_review(
            price numeric, area numeric, transaction text, title text, description text)
        RETURNS jsonb LANGUAGE sql IMMUTABLE AS $fn$
            SELECT {{ adapter.quote(target.schema) }}.listing_value_review(price, area, transaction, title, description, true);
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.project_at_location(value text, pattern text)
        RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $fn$
            SELECT content ~* pattern
                AND content !~* ('(gần|cách|cạnh|giáp|đối diện|sát|kề|đến|tới|lân cận|không thuộc)[^,;.!?\n]{0,50}(' || pattern || ')')
                AND content !~* ('\mview[[:space:]]+((hướng|về|sang|nhìn ra|trực diện|toàn cảnh)[[:space:]]+)?(' || pattern || ')')
            FROM (SELECT regexp_replace(normalize(value, NFC),
                '\mgần[[:space:]]+full[[:space:]]+(đồ|nội thất)\M', 'full nội thất', 'gi') AS content) cleaned;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_date(value text)
        RETURNS date LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        BEGIN
            IF value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
                RETURN NULL;
            END IF;
            RETURN value::date;
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
            RETURN NULL;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_timestamp(value text)
        RETURNS timestamptz LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        BEGIN
            IF value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$' THEN
                RETURN NULL;
            END IF;
            RETURN value::timestamptz;
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow OR SQLSTATE '22009' THEN
            RETURN NULL;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.bedroom_candidates(value text)
        RETURNS integer[] LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text;
            matches text[];
            candidates integer[] := ARRAY[]::integer[];
        BEGIN
            IF value IS NULL THEN RETURN candidates; END IF;
            content := lower(regexp_replace(replace(replace(normalize(value, NFC), '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g'));
            IF content ~ '(^|[^[:alnum:]])[0-9]+[[:space:]]*([-–—/+]|đến|tới|hoặc|hay|or)[[:space:]]*[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '(^|[^[:alnum:]])[0-9]+[.,][[:space:]]*[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)[[:space:]]*[:=]?[[:space:]]*[0-9]+[[:space:]]*([-–—/+]|đến|tới|hoặc|hay|or)[[:space:]]*[0-9]+'
                OR content ~ '(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)[[:space:]]*[:=][[:space:]]*[0-9]+[.,][[:space:]]*[0-9]+'
                OR content ~ '[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ\M|phong[[:space:]]*ngu\M|bedrooms?\M)[[:space:]]*[+][[:space:]]*[0-9]+\M'
                OR content ~ '[0-9]+[[:space:]]*(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)\M[[:space:]]*([-–—/]|đến|tới|hoặc|hay|or)[[:space:]]*[0-9]+[[:space:]]*(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)\M'
                OR content ~ '\m(từ|tu|ít nhất|it nhat|tối thiểu|toi thieu|hơn|hon|trên|tren)[[:space:]]+[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ\M|phong[[:space:]]*ngu\M|bedrooms?\M)[[:space:]]*(trở lên|tro len|trở xuống|tro xuong|/[[:space:]]*(tầng|tang|căn|can)\M)'
                OR content ~ '\m(mỗi|moi)[[:space:]]+(tầng|tang|căn|can)[[:space:]]+(có[[:space:]]+|co[[:space:]]+|gồm[[:space:]]+|gom[[:space:]]+)?[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR regexp_count(content, '\m(tầng|tang|lầu|lau)[[:space:]]*([0-9]+|trệt|tret)[^0-9,;.!?\n]{0,40}[0-9]+[[:space:]]*(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)\M') > 1
            THEN RETURN NULL; END IF;
            FOR matches IN SELECT regexp_matches(content,
                '(^|[^[:alnum:]+/.-])([0-9]{1,3})[[:space:]]*(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)(?=[^[:alnum:]]|$)', 'g')
            LOOP candidates := array_append(candidates, matches[2]::integer); END LOOP;
            FOR matches IN SELECT regexp_matches(content,
                '(^|[^[:alnum:]])(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)([[:space:]]*[:=][[:space:]]*)([0-9]{1,3})(?=[^[:alnum:]+/-]|$)', 'g')
            LOOP candidates := array_append(candidates, matches[4]::integer); END LOOP;
            RETURN ARRAY(SELECT DISTINCT n FROM unnest(candidates) AS n ORDER BY n);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.geo_key(value text)
        RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $fn$
            SELECT regexp_replace(regexp_replace(
                replace(translate(normalize(lower(btrim(value)), NFD),
                    U&'\0300\0301\0303\0309\0323\0302\0306\031B', ''), 'đ', 'd'),
                '^(tinh|thanh pho|tp)[.]?[[:space:]]*', ''), '[^a-z0-9]', '', 'g');
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.clean_admin(value text, kind text)
        RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE
            content text := nullif(btrim(regexp_replace(replace(normalize(value, NFC), chr(160), ' '), '[[:space:]]+', ' ', 'g')), '');
            composite text[];
        BEGIN
            content := regexp_replace(content, '[[:space:]]*\((cũ|mới)\)[[:space:]]*$', '', 'i');
            IF kind = 'ward' THEN
                content := regexp_replace(content, '^(phường[[:space:]]+|p[.][[:space:]]*|p[[:space:]]+)', 'Phường ', 'i');
                content := regexp_replace(content, '^(xã[[:space:]]+|x[.][[:space:]]*|x[[:space:]]+)', 'Xã ', 'i');
                content := regexp_replace(content, '^(thị trấn[[:space:]]+|tt[.][[:space:]]*)', 'Thị trấn ', 'i');
                content := regexp_replace(content, '^đặc khu[[:space:]]+', 'Đặc khu ', 'i');
            ELSIF kind = 'district' THEN
                content := regexp_replace(content, '^(quận[[:space:]]+|q[.][[:space:]]*|q[[:space:]]+)', 'Quận ', 'i');
                content := regexp_replace(content, '^(huyện[[:space:]]+|h[.][[:space:]]*|h[[:space:]]+)', 'Huyện ', 'i');
                content := regexp_replace(content, '^(thị xã[[:space:]]+|tx[.][[:space:]]*)', 'Thị xã ', 'i');
                content := regexp_replace(content, '^(thành phố[[:space:]]+|tp[.][[:space:]]*|tp[[:space:]]+)', 'Thành phố ', 'i');
                composite := regexp_match(content, '^(Thành phố[[:space:]]+(.+?))[[:space:]]*[-–—][[:space:]]*(Quận|Huyện)[[:space:]]+(.+)$', 'i');
                IF composite IS NOT NULL THEN
                    IF {{ adapter.quote(target.schema) }}.geo_key(composite[2]) = {{ adapter.quote(target.schema) }}.geo_key(composite[4]) THEN
                        content := composite[1];
                    ELSE
                        content := composite[3] || ' ' || composite[4];
                    END IF;
                END IF;
            END IF;
            RETURN content;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.admin_key(value text, kind text)
        RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $fn$
            SELECT nullif(regexp_replace({{ adapter.quote(target.schema) }}.geo_key(
                regexp_replace({{ adapter.quote(target.schema) }}.clean_admin(normalize(value, NFC), kind),
                    '^(phường|xã|thị trấn|đặc khu|quận|huyện|thị xã|thành phố)[[:space:]]+', '', 'i')),
                '^0+([0-9]+)$', '\1'), '');
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.ward_text_candidates(value text, origin text)
        RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            remaining text;
            matches text[];
            words text[];
            label text;
            prefix text;
            suffix text;
            position integer;
            mention integer := 0;
            token integer;
            explicit_current boolean;
            result jsonb := '[]'::jsonb;
        BEGIN
            remaining := normalize(value, NFC);
            IF remaining IS NULL OR remaining !~* '(phường|xã|đặc khu|thị trấn|p[.]|x[.])' THEN RETURN result; END IF;
            remaining := regexp_replace(remaining, '<(br[[:space:]]*/?|/p|/div)[[:space:]]*>', E'\n', 'gi');
            remaining := regexp_replace(replace(replace(remaining, '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g');
            remaining := regexp_replace(remaining, '(^|[\n])[^\n]*(liên hệ|môi giới|văn phòng|công ty)[^\n]*(phường|xã|p[.])[^\n]*', E'\n', 'gi');
            remaining := regexp_replace(remaining, '(phường|xã|đặc khu|thị trấn)[[:blank:]]+mới[[:blank:]]*:[[:blank:]]*', 'nay thuộc \1 ', 'gi');
            LOOP
                matches := regexp_match(remaining,
                    '((^|[\n,;.!?()])([^\n,;.!?()]*?)\m(phường|xã|đặc khu|thị trấn|p[.]|x[.])[[:blank:]]*([[:alpha:]0-9]+(?:[[:blank:]]+[[:alpha:]0-9]+){0,6}))', 'i');
                EXIT WHEN matches IS NULL;
                position := strpos(remaining, matches[1]);
                remaining := substring(remaining from position + length(matches[1]));
                prefix := lower(matches[3]);
                IF prefix ~ '(gần|cách|đối diện|lân cận|giáp|xung quanh|liên hệ|môi giới|văn phòng|công ty|kết nối|di chuyển|đi đến|đi tới|không phải|không thuộc|liền kề)'
                    OR prefix ~ '\msát[[:blank:]]*$'
                    OR prefix ~ '\mthị[[:blank:]]*$'
                    OR matches[5] ~* '\m(và|hoặc|phường|xã)\M' THEN CONTINUE; END IF;
                words := regexp_split_to_array(btrim(matches[5]), '[[:blank:]]+');
                explicit_current := prefix ~ '(nay[[:blank:]]+(là|thuộc)|sau[[:blank:]]+(sáp nhập|sắp xếp))';
                IF lower(words[1]) = 'mới' THEN words := words[2:]; explicit_current := true; END IF;
                label := case lower(matches[4]) when 'p.' then 'Phường' when 'x.' then 'Xã' else initcap(matches[4]) end;
                mention := mention + 1;
                FOR token IN 1..least(coalesce(cardinality(words), 0), 6) LOOP
                    suffix := concat_ws(' ', nullif(array_to_string(words[token + 1:], ' '), ''), nullif(left(remaining, 150), ''));
                    result := result || jsonb_build_array(jsonb_build_object(
                        'name', label || ' ' || array_to_string(words[1:token], ' '),
                        'kind', lower(label), 'origin', origin, 'mention', mention, 'token_count', token,
                        'allow_current_only', origin in ('title', 'address', 'ward')
                            or prefix ~ '\m(địa chỉ|tọa lạc|toạ lạc|vị trí|tại|bán|cho thuê|nhà)\M',
                        'explicit_current', explicit_current, 'rest', suffix));
                END LOOP;
            END LOOP;
            RETURN result;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.street_candidates(value text)
        RETURNS text[] LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text;
            matches text[];
            candidate text;
            street text;
            street_name text;
            prefix text;
            candidates text[] := ARRAY[]::text[];
        BEGIN
            IF value IS NULL THEN RETURN candidates; END IF;
            content := regexp_replace(normalize(value, NFC), '<(br[[:space:]]*/?|/p|/div)[[:space:]]*>', E'\n', 'gi');
            content := regexp_replace(replace(replace(content, '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g');
            content := regexp_replace(content,
                '(đường[[:blank:]]+liên)[[:blank:]]+(phường|huyện)\M', '\1_\2', 'gi');
            content := regexp_replace(content, '\m(huyện)[[:blank:]]+(lộ)\M', '\1_\2', 'gi');
            content := regexp_replace(content,
                '\m(đường|phố|ngõ|ngách|hẻm)[[:blank:]]+[0-9]+[.,][0-9]+[[:blank:]]*m\M', '\1 nội bộ', 'gi');
            content := regexp_replace(content,
                '(^|[\n])[^\n]*(liên hệ|môi giới|văn phòng|công ty)[^\n]*(địa chỉ|đ/c|đc)[[:space:]]*:[^\n]*', E'\n', 'gi');
            FOR matches IN SELECT regexp_matches(content,
                '(^|[\n;])([^\n;]*?)(địa chỉ|đ/c|đc)[[:space:]]*:[[:space:]]*([^\n;]{4,200})', 'gi')
            LOOP
                prefix := lower(matches[2]);
                candidate := btrim(split_part(matches[4], ',', 1));
                candidate := regexp_replace(candidate,
                    '[[:blank:]_]+[^[:alnum:]/]*(diện tích|dt|kết cấu)\M.*$', '', 'i');
                IF prefix ~ '(liên hệ|môi giới|văn phòng|công ty|giao dịch)' THEN CONTINUE; END IF;
                IF candidate ~* '^(số[[:space:]]+)?[0-9]{1,5}[[:alpha:]]?(/[0-9[:alpha:]-]+)*[[:space:]]+[[:alpha:]]'
                    AND candidate !~* '(triệu|tỷ|m2|m²|liên hệ|điện thoại|gần|cách)'
                    AND candidate !~* '^[0-9]+[[:space:]]+(mặt tiền|tầng|lầu|pn|phòng)\M' THEN
                    candidates := array_append(candidates,
                        regexp_replace(candidate, '(liên|huyện)_(phường|huyện|lộ)\M', '\1 \2', 'gi'));
                END IF;
            END LOOP;
            FOR matches IN SELECT regexp_matches(content,
                '(^|[\n,;.!?])([^\n,;.!?]*?)(?:((?:số[[:blank:]]+)?[0-9]{1,5}[[:alpha:]]?(?:/[0-9[:alpha:]-]+)*[[:blank:]]+)?((?:đường|phố|ngõ|ngách|hẻm|quốc lộ|tỉnh lộ|đại lộ)[[:blank:]]+[^\n,;.!?()|]{2,120}))', 'gi')
            LOOP
                prefix := lower(matches[2]);
                IF prefix ~ '(gần|cách|kết nối|đi ra|ra tới|liên hệ|môi giới|văn phòng|công ty|quy hoạch)'
                    OR prefix ~ '[0-9]+([.,][0-9]+)*[[:blank:]]*(m|km)\M[^,;.!?\n]{0,15}\m(ra|đến|tới)\M'
                    OR prefix ~ '\m(từ|ra|qua|đến|tới)[[:space:]]*$'
                    OR prefix ~ '\mthành[[:space:]]*$'
                    OR coalesce(matches[3], '') ~* '^[0-9]+m[[:blank:]]+$'
                    OR matches[4] ~* '^(phố|đường)[[:space:]]+[0-9]+[[:space:]]+(tầng|lầu)\M'
                THEN CONTINUE; END IF;
                candidate := btrim(case when prefix ~ '(địa chỉ|đ/c|đc)[[:space:]]*:[[:space:]]*$'
                        OR coalesce(matches[3], '') ~* '^số[[:space:]]+'
                    then coalesce(matches[3], '') else '' end || matches[4]);
                IF regexp_replace(matches[4], '^[^[:space:]]+([[:space:]]+lộ)?[[:space:]]+', '', 'i')
                    ~* '\m(đường|phố|ngõ|ngách|hẻm|quốc lộ|tỉnh lộ|đại lộ)[[:space:]]+'
                THEN CONTINUE; END IF;
                candidate := regexp_replace(candidate,
                    '[[:space:]]+((thuộc|tại|diện tích|dt|giá|kết cấu|nhà|hẻm|ngõ|rộng|ngang|gần|cách|liên hệ|lh|sổ|pháp lý|ô tô|oto|xe hơi|thông|view|chỉ|đẹp|bán|cho thuê|kinh doanh|kd|hướng|tọa lạc|toạ lạc|địa chỉ|đc|phường|quận|xã|huyện|thành phố|kdc|kđt|khu dân cư|khu đô thị|tòa|toà|chung cư|dự án|tầng|lầu|trệt|lửng|vỉa hè|vị trí|với)\M|p[.]|q[.]|tp[.]|đ/c|dài[[:space:]]+[0-9]|\+|[-–—][[:space:]]|\|).*$', '', 'i');
                candidate := regexp_replace(candidate,
                    '[[:space:]]+[0-9]+([.,][0-9]+)?[[:blank:]]*[x×*][[:blank:]]*[0-9]+.*$', '', 'i');
                candidate := regexp_replace(candidate,
                    '^((đường|phố)[[:space:]]+(số[[:space:]]+)?[0-9]+[[:alpha:]]?)[[:space:]]+khu\M.*$', '\1', 'i');
                candidate := regexp_replace(candidate, '(liên|huyện)_(phường|huyện|lộ)\M', '\1 \2', 'gi');
                candidate := btrim(regexp_replace(candidate, '[[:space:]]+', ' ', 'g'), ' -:');
                street := regexp_replace(candidate, '^(số[[:space:]]+)?[0-9]{1,5}[[:alpha:]]?(/[0-9[:alpha:]-]+)*[[:space:]]+', '', 'i');
                street_name := regexp_replace(street, '^(đường|phố|ngõ|ngách|hẻm|quốc lộ|tỉnh lộ|đại lộ)[[:space:]]+', '', 'i');
                IF street ~* '^(đường|phố|ngõ|ngách|hẻm)[[:space:]]+(trước|sau|bên|hông|chính|nội khu|nội bộ|mặt|cụt|thương mại|nhựa|bê tông|đất|xe|ô tô|oto|thông|lớn|nhỏ|to|đẹp|quy hoạch|kinh doanh|hiện hữu|hơn|đi|vào|ra|có|mới|cực|đang|đã|trải|trục|hai chiều|một chiều|thẳng|và|xanh|[0-9]+[[:space:]]*(m|gác)\M)'
                    OR street ~* '^(đường|phố|ngõ|ngách|hẻm)$'
                    OR street_name ~* '\m(và|hoặc)\M'
                    OR NOT (street_name ~ '^[[:upper:]0-9]' OR street_name ~* '^(số[[:space:]]+[0-9]|ql[[:space:]]*[0-9]|đt[[:space:]]*[0-9])')
                    OR candidate ~* '[[:space:]][0-9]+([.,][0-9]+)?[[:space:]]*(m2|m²|tầng|lầu|triệu|tỷ|tỉ|tr|ty|nghìn)\M'
                    OR candidate ~* '\m(thang máy|ban công|thanh toán)\M'
                    OR candidate ~* '^(phố|đường)[[:space:]]+([0-9]+[[:space:]]+)?(tầng|lầu|cực|tốt|đẹp|mới|liền kề)\M'
                THEN CONTINUE; END IF;
                candidates := array_append(candidates, candidate);
            END LOOP;
            RETURN ARRAY(SELECT min(n) FROM unnest(candidates) AS n
                GROUP BY {{ adapter.quote(target.schema) }}.geo_key(n) ORDER BY min(n));
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.listing_streets(value text, district text)
        RETURNS text[] LANGUAGE sql IMMUTABLE AS $fn$
            WITH administrative AS (
                SELECT {{ adapter.quote(target.schema) }}.admin_key(district, 'district') AS district_key
            ), candidates AS (
                SELECT candidate, district_key,
                    case when district_key ~ '^[0-9]+$' then regexp_replace(candidate,
                        '([[:space:]]+p[.]?[[:space:]]*[0-9]+)?[[:space:]]+(q[.]?[[:space:]]*|quận[[:space:]]*)' || district_key || '[[:space:]]*$', '', 'i')
                        else candidate end as without_district
                FROM administrative CROSS JOIN LATERAL
                    unnest({{ adapter.quote(target.schema) }}.street_candidates(value)) AS candidate
            ), cleaned AS (
                SELECT case when without_district ~* '^(đường|phố|ngõ|ngách|hẻm|quốc lộ|tỉnh lộ|đại lộ)$'
                    then candidate else without_district end as candidate, district_key
                FROM candidates
            )
            SELECT ARRAY(SELECT DISTINCT candidate FROM cleaned
                WHERE district_key IS NULL OR district_key ~ '^[0-9]+$'
                    OR right({{ adapter.quote(target.schema) }}.geo_key(candidate), length(district_key)) <> district_key
                    OR {{ adapter.quote(target.schema) }}.geo_key(candidate) IN (
                        SELECT prefix || district_key FROM unnest(ARRAY[
                            'duong', 'pho', 'ngo', 'ngach', 'hem', 'quoclo', 'tinhlo', 'dailo']) AS prefix)
                ORDER BY candidate);
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.address_part(value text)
        RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE
            content text := btrim(normalize(value, NFC));
            street text;
            identifier_prefix text := '(^|[[:space:]])(lô|số|đường|phố|ngõ|ngách|hẻm|tòa|toà|block|khu|quốc lộ|tỉnh lộ|đại lộ|căn([[:space:]]+hộ)?|nhà|tầng)$';
        BEGIN
            content := regexp_replace(content,
                '[[:blank:]_-]*[^[:alnum:]/][^[:alnum:]/]{0,12}(diện tích|kết cấu|giá[[:blank:]]+(bán|thuê))\M.*$', '', 'i');
            IF content ~* '^(diện tích|kết cấu|giá[[:blank:]]+(bán|thuê))\M' THEN RETURN NULL; END IF;
            street := regexp_replace(content,
                '[[:space:]]+[pf]([.][[:space:]]*|[[:space:]]+|(?=[0-9]))[^,;]{0,80}?q[.]?[[:space:]]*[0-9]+[[:space:]]*(cũ)?[[:space:].]*$', '', 'i');
            IF street !~* identifier_prefix THEN content := street; END IF;
            street := regexp_replace(content,
                '[[:space:]]+q[.]?[[:space:]]*[0-9]+[[:space:]]*(cũ)?[[:space:].]*$', '', 'i');
            IF street !~* identifier_prefix THEN content := street; END IF;
            street := regexp_replace(content,
                '[[:space:]]+[pf]([.][[:space:]]*[[:alpha:]]|[[:space:]]+[[:alpha:]]|[.]?[[:space:]]*[0-9]+([[:space:]#.]|$))[^,;]*$', '', 'i');
            IF street !~* identifier_prefix THEN content := street; END IF;
            RETURN nullif(btrim(content, ' .-'), '');
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.address_is_partial(
            value text, province text, district text, ward text, aliases text[])
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $fn$
            SELECT NOT EXISTS (
                SELECT 1 FROM regexp_split_to_table(coalesce(value, ''), E'[,;\n\r]+') AS part
                WHERE nullif(btrim(part), '') IS NOT NULL
                    AND btrim(part) !~* '^(phường[[:space:]]|xã[[:space:]]|thị trấn[[:space:]]|đặc khu[[:space:]]|quận[[:space:]]|huyện[[:space:]]|thị xã[[:space:]]|p[.]|q[.]|x[.]|h[.]|tt[.]|tx[.])'
                    AND {{ adapter.quote(target.schema) }}.geo_key(part) <> ALL(array_remove(ARRAY[
                        {{ adapter.quote(target.schema) }}.geo_key(province),
                        {{ adapter.quote(target.schema) }}.geo_key(district),
                        {{ adapter.quote(target.schema) }}.geo_key(ward)], NULL))
                    AND NOT ({{ adapter.quote(target.schema) }}.geo_key(part) = ANY(coalesce(aliases, ARRAY[]::text[])))
            );
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.address_admin(value text, kind text)
        RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE candidates text[];
        BEGIN
            SELECT array_agg(DISTINCT {{ adapter.quote(target.schema) }}.clean_admin(btrim(part), kind))
            INTO candidates
            FROM regexp_split_to_table(value, E'[,;\n\r]+') AS part
            WHERE (kind = 'ward' AND btrim(part) ~* '^(phường[[:space:]]+|xã[[:space:]]+|thị trấn[[:space:]]+|đặc khu[[:space:]]+|p[.]|p[[:space:]]+|x[.]|x[[:space:]]+|tt[.])')
               OR (kind = 'district' AND btrim(part) ~* '^(quận[[:space:]]+|huyện[[:space:]]+|thị xã[[:space:]]+|q[.]|q[[:space:]]+|h[.]|h[[:space:]]+|tx[.])');
            RETURN CASE WHEN cardinality(candidates) = 1 THEN candidates[1] END;
        END;
        $fn$;

{% endmacro %}

{% macro transform_listings(source_name) %}
with province_aliases as (
    select province_name, unnest(string_to_array(alias_keys, '|')) as alias_key
    from {{ ref('provinces') }}
), province_alias_groups as (
    select province_name, array_agg(alias_key) as aliases
    from province_aliases group by province_name
), ward_dictionary as materialized (
    select distinct province_name,
        {{ adapter.quote(target.schema) }}.admin_key(ward_name_new, 'ward') as name_key,
        substring(lower(ward_name_new) from '^(phường|xã|thị trấn|đặc khu)(?=[[:space:]])') as kind,
        ward_code, ward_name_new, true as current_name
    from {{ ref('ward_map') }}
    union
    select distinct province_name,
        {{ adapter.quote(target.schema) }}.admin_key(ward_old, 'ward'),
        substring(lower(ward_old) from '^(phường|xã|thị trấn|đặc khu)(?=[[:space:]])'),
        null::text, null::text, false
    from {{ ref('ward_map') }} where nullif(ward_old, '') is not null
), ward_names as materialized (
    select *, bool_or(not current_name) over (partition by province_name, kind, name_key) as has_old_name
    from ward_dictionary
), extracted as materialized (
    select
        r.source_file,
        r.source_record_index,
        to_jsonb(r) - array['id', 'source_file', 'source_record_index', 'loaded_at']::text[] as raw_payload,
        r.loaded_at,
        lower(nullif(btrim(r.source::text), '')) as source_name,
        nullif(btrim(r.source_listing_id::text), '') as source_listing_id,
        nullif(btrim(r.listing_url::text), '') as listing_url,
        nullif(btrim(r.title::text), '') as title,
        nullif(btrim(r.description::text), '') as description,
        lower(nullif(btrim(r.transaction_type::text), '')) as transaction_type,
        coalesce(lower(nullif(btrim(r.property_type::text), '')), 'unknown') as property_type_code,
        nullif(btrim(r.price::text), '') as price_reported,
        nullif(btrim(r.area::text), '') as area_reported,
        nullif(btrim(r.bedrooms::text), '') as bedrooms_reported,
        nullif(btrim(r.province::text), '') as province_reported,
        nullif(btrim(r.district::text), '') as district_reported,
        nullif(btrim(r.ward::text), '') as ward_reported,
        nullif(btrim(r.address::text), '') as address_reported,
        lower(nullif(btrim(to_jsonb(r) ->> 'address_system'), '')) as address_system,
        nullif(btrim(r.published_date::text), '') as published_date_reported,
        nullif(btrim(r.scraped_at::text), '') as scraped_at_reported,
        nullif(btrim(r.crawl_run_id::text), '') as crawl_run_id
    from {{ source('raw', 'raw_listings') }} r
    {% if source_name == 'nhatot' %}
    where coalesce(lower(btrim(r.source::text)), '') not in ('muaban', 'bds123')
    {% else %}
    where lower(btrim(r.source::text)) = '{{ source_name }}'
    {% endif %}
), parsed as (
    select
        e.*,
        md5(jsonb_build_array(e.source_name, province_reported, district_reported,
            ward_reported, address_reported, address_system)::text) as location_input_key,
        s.source_key,
        {{ adapter.quote(target.schema) }}.try_numeric(price_reported) as price_numeric,
        {{ adapter.quote(target.schema) }}.try_numeric(area_reported) as area_numeric,
        {{ adapter.quote(target.schema) }}.try_numeric(bedrooms_reported) as bedrooms_reported_value,
        {{ adapter.quote(target.schema) }}.try_date(published_date_reported) as published_date,
        {{ adapter.quote(target.schema) }}.try_timestamp(scraped_at_reported) as scraped_at,
        case
            when price_reported is null then 'unknown'
            when lower(btrim(regexp_replace(replace(normalize(price_reported, NFC), chr(160), ' '), '[[:space:]]+', ' ', 'g'))) in ('thỏa thuận', 'thoả thuận') then 'negotiable'
            else 'fixed'
        end as price_type_reported
    from extracted e
    left join {{ ref('sources') }} s on e.source_name = s.source_name
), reviewed as (
    select p.*, case when
        (transaction_type = 'sale' and (price_numeric between 0.01 and 99999.99 or price_numeric > 100000000000000))
        or (transaction_type = 'rent' and (price_numeric between 0.01 and 9999.99 or price_numeric > 100000000000))
        or area_numeric > 1000000 or area_numeric > 0 and area_numeric < 1
        or area_reported is null or price_reported is null
        or source_name <> 'nhatot' and price_numeric > 0 and area_numeric > 1 and coalesce(title, '') || ' ' || coalesce(description, '')
            ~* '/[[:blank:]]*(m[[:blank:]]*(²|2|\^[[:blank:]]*2)|ha)(?=[^[:alnum:]]|$)'
    then {{ adapter.quote(target.schema) }}.listing_value_review(
        price_numeric, area_numeric, transaction_type, title, description, source_name <> 'nhatot')
    end as value_review
    from parsed p
), typed as materialized (
    select r.*,
        case when price_reported is not null and price_numeric is null then null
            else coalesce((value_review ->> 'price')::numeric, price_numeric) end as price_value,
        case when area_reported is not null and area_numeric is null then null
            else coalesce((value_review ->> 'area')::numeric, area_numeric) end as area_value,
        case when price_type_reported = 'unknown' and (value_review ->> 'price') is not null
            then 'fixed' else price_type_reported end as price_type
    from reviewed r
), location_inputs as materialized (
    select distinct location_input_key, source_name, province_reported, district_reported,
        ward_reported, address_reported, address_system
    from typed
), normalized_locations as materialized (
    select
        t.location_input_key,
        coalesce(p.province_name, ap.province_name) as province_name,
        {{ adapter.quote(target.schema) }}.clean_admin(coalesce(
            case when source_name = 'bds123' then {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'district') end,
            district_reported, case when address_system is distinct from 'current'
                then {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'district') end), 'district') as district_name,
        {{ adapter.quote(target.schema) }}.clean_admin(coalesce(
            case when source_name = 'bds123' then {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'ward') end,
            ward_reported,
            {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'ward')), 'ward') as ward_name,
        nullif(btrim(regexp_replace(regexp_replace(replace(address_reported, chr(160), ' '),
            '[[:space:]]+', ' ', 'g'), '[[:space:]]*,[[:space:]]*', ', ', 'g'), ' ,'), '') as address_base
    from location_inputs t
    left join province_aliases p on {{ adapter.quote(target.schema) }}.geo_key(province_reported) = p.alias_key
    left join province_aliases ap on p.province_name is null
        and {{ adapter.quote(target.schema) }}.geo_key(
            regexp_replace(substring(btrim(address_reported, ' ,') from E'[^,;\n\r]+$'),
                '[[:space:]]*\((cũ|mới)\)[[:space:]]*$', '', 'i')
        ) = ap.alias_key
), location_flags as materialized (
    select h.*, {{ adapter.quote(target.schema) }}.address_is_partial(
        h.address_base, h.province_name, h.district_name, h.ward_name, g.aliases) as address_partial
    from normalized_locations h
    left join province_alias_groups g on h.province_name = g.province_name
), hints as materialized (
    select t.*, n.province_name, n.district_name, n.ward_name, n.address_base, n.address_partial,
        case when bedrooms_reported is null and property_type_code not in ('land', 'commercial')
            then {{ adapter.quote(target.schema) }}.bedroom_candidates(title) else array[]::integer[] end as title_bedrooms,
        case when bedrooms_reported is null and property_type_code not in ('land', 'commercial')
            then {{ adapter.quote(target.schema) }}.bedroom_candidates(description) else array[]::integer[] end as description_bedrooms
    from typed t
    join location_flags n using (location_input_key)
), address_hints as materialized (
    select h.*,
        case when address_partial then {{ adapter.quote(target.schema) }}.listing_streets(title, district_name)
            else ARRAY[]::text[] end as title_streets,
        case when address_partial then {{ adapter.quote(target.schema) }}.listing_streets(description, district_name)
            else ARRAY[]::text[] end as description_streets
    from hints h

), ward_mentions as materialized (
    select h.source_file, h.source_record_index, h.province_name,
        mention.*, {{ adapter.quote(target.schema) }}.admin_key(mention.name, 'ward') as name_key
    from address_hints h
    cross join lateral jsonb_to_recordset(case when h.address_system = 'current' then '[]'::jsonb
                    else {{ adapter.quote(target.schema) }}.ward_text_candidates(h.title, 'title')
                        || {{ adapter.quote(target.schema) }}.ward_text_candidates(h.description, 'description')
                        || {{ adapter.quote(target.schema) }}.ward_text_candidates(h.address_reported, 'address')
                        || {{ adapter.quote(target.schema) }}.ward_text_candidates(
                            case when h.ward_reported ~* '\([[:space:]]*mới[[:space:]]*\)' then h.ward_reported end, 'ward') end) as mention(
        name text, kind text, origin text, mention integer, token_count integer,
        explicit_current boolean, rest text, allow_current_only boolean)
), matched_wards as materialized (
    select m.source_file, m.source_record_index, wn.*, g.aliases as province_alias_keys, m.origin, m.mention,
        m.token_count, m.explicit_current, m.rest, m.allow_current_only,
        max(m.token_count) over (
            partition by m.source_file, m.source_record_index, m.origin, m.mention
        ) as longest_name
    from ward_mentions m
    join ward_names wn on wn.province_name = m.province_name
        and wn.kind = m.kind and wn.name_key = m.name_key
    left join province_alias_groups g on g.province_name = m.province_name
), ward_text_hints as (
    select source_file, source_record_index,
        jsonb_agg(jsonb_build_object('ward_code', ward_code, 'ward_name', ward_name_new)
            order by ward_code) as candidates
    from (
        select distinct source_file, source_record_index, matched.ward_code, matched.ward_name_new
        from matched_wards matched
        where matched.current_name and matched.token_count = matched.longest_name
                and (matched.rest ~ '^[[:space:]]*($|[,;.!?():/+–—-])'
                    or matched.rest ~* '^[[:space:]]*(mới|sau|đường|phố|quận|huyện|thành phố|tỉnh|tp[.]|q[.]|h[.]|nhà|diện tích|dt|giá|có|gồm|rộng|đẹp|chỉ)\M'
                    or {{ adapter.quote(target.schema) }}.geo_key(split_part(matched.rest, ',', 1)) = any(matched.province_alias_keys)
                    ) and (
                matched.explicit_current
                or matched.rest ~* '^[[:space:]]*(\([[:space:]]*mới[[:space:]]*\)|mới\M|sau[[:space:]]+sáp nhập)'
                or {{ adapter.quote(target.schema) }}.geo_key(substring(matched.rest
                        from '^[[:space:]]*,[[:space:]]*([^,;()\n]{1,60})[[:space:]]+mới[[:space:]]*\)')) = any(matched.province_alias_keys)
                or (matched.allow_current_only and not matched.has_old_name)
            )
    ) distinct_hints
    group by source_file, source_record_index
), project_hints as (
    select distinct h.source_file, h.source_record_index, p.ward_code, p.ward_name
    from address_hints h
    join {{ ref('project_locations') }} p on p.province_name = h.province_name
        and h.property_type_code = 'apartment' and h.address_system is distinct from 'current'
        and (
            {{ adapter.quote(target.schema) }}.project_at_location(h.title, p.title_pattern)
            or {{ adapter.quote(target.schema) }}.project_at_location(h.address_reported, p.title_pattern)
        )
), ward_hints as (
    select source_file, source_record_index,
        jsonb_agg(jsonb_build_object('ward_code', ward_code, 'ward_name', ward_name)
            order by ward_code) as candidates
    from (
        select t.source_file, t.source_record_index, h.ward_code, h.ward_name
        from ward_text_hints t
        cross join lateral jsonb_to_recordset(t.candidates) as h(ward_code text, ward_name text)
        union
        select source_file, source_record_index, ward_code, ward_name from project_hints
    ) all_hints
    group by source_file, source_record_index
), enriched as (
    select
        h.*,
        case
            when bedrooms_reported is not null then bedrooms_reported_value
            when title_bedrooms is null or description_bedrooms is null then null
            when cardinality(c.candidates) = 1 then c.candidates[1]
        end as bedrooms_value,
        case
            when bedrooms_reported is not null then 'source'
            when title_bedrooms is null or description_bedrooms is null or cardinality(c.candidates) > 1 then 'ambiguous'
            when cardinality(title_bedrooms) = 1 then 'title'
            when cardinality(description_bedrooms) = 1 then 'description'
            else 'unknown'
        end as bedrooms_source,
        case when cardinality(a.candidates) = 1 then
            concat_ws(', ', a.candidates[1], coalesce(address_base,
                nullif(concat_ws(', ', ward_name, district_name, province_name), '')))
            else address_base end as address_clean,
        case
            when cardinality(a.candidates) > 1 then 'ambiguous'
            when cardinality(title_streets) = 1 then 'title'
            when cardinality(description_streets) = 1 then 'description'
            when address_base is not null then 'source'
            else 'unknown'
        end as address_source,
        coalesce(wh.candidates, '[]'::jsonb) as ward_current_hints
    from address_hints h
    left join lateral (
        select array_agg(distinct n) as candidates
        from unnest(h.title_bedrooms || h.description_bedrooms) as n
    ) c on true
    left join lateral (
        select array_agg(candidate) as candidates from (
            select min(n) as candidate from unnest(h.title_streets || h.description_streets) as n
            group by {{ adapter.quote(target.schema) }}.geo_key(n)
        ) distinct_streets
    ) a on true
    left join ward_hints wh on wh.source_file = h.source_file
        and wh.source_record_index = h.source_record_index
), evaluated as (
    select
        t.*,
        md5(jsonb_build_array(source_key, source_listing_id, crawl_run_id)::text) as listing_fact_key,
        md5(jsonb_build_array(source_name, province_reported, district_reported, ward_reported,
            province_name, district_name, ward_name, address_system, ward_current_hints)::text) as location_key,
        md5(raw_payload::text) as payload_key,
        jsonb_path_query_array(
            jsonb_build_array(
                case when source_key is null then
                    jsonb_build_object('field', 'source', 'code', 'INVALID_SOURCE', 'message', 'Missing or unsupported source') end,
                case when source_listing_id is null or length(source_listing_id) > 100 then
                    jsonb_build_object('field', 'source_listing_id', 'code', 'INVALID_LISTING_ID', 'message', 'Expected a nonempty listing ID of at most 100 characters') end,
                case when transaction_type is null or transaction_type not in ('sale', 'rent') then
                    jsonb_build_object('field', 'transaction_type', 'code', 'INVALID_TRANSACTION', 'message', 'Expected sale or rent') end,
                case when property_type_code not in ('apartment', 'house', 'land', 'room', 'commercial', 'other', 'unknown') then
                    jsonb_build_object('field', 'property_type', 'code', 'INVALID_PROPERTY_TYPE', 'message', 'Unsupported property type') end,
                case when address_system is not null and address_system not in ('current', 'legacy') then
                    jsonb_build_object('field', 'address_system', 'code', 'INVALID_ADDRESS_SYSTEM', 'message', 'Expected current, legacy or null') end,
                case when crawl_run_id is null or length(crawl_run_id) > 64 then
                    jsonb_build_object('field', 'crawl_run_id', 'code', 'INVALID_RUN_ID', 'message', 'Missing or oversized crawler run ID') end,
                case when scraped_at is null then
                    jsonb_build_object('field', 'scraped_at', 'code', 'INVALID_SCRAPED_AT', 'message', 'Expected an ISO timestamp with an explicit timezone') end,
                case when published_date_reported is not null and published_date is null then
                    jsonb_build_object('field', 'published_date', 'code', 'INVALID_PUBLISHED_DATE', 'message', 'Expected YYYY-MM-DD or null') end,
                case when price_type = 'fixed' and (
                    price_value is null or price_value <= 0 or round(price_value, 2) <= 0
                    or round(price_value, 2) >= 10000000000000000000000::numeric
                ) then
                    jsonb_build_object('field', 'price', 'code', 'INVALID_PRICE', 'message', 'Expected a positive finite price that fits numeric(24,2)') end,
                case when value_review ->> 'price_error' is not null then
                    jsonb_build_object('field', 'price', 'code', value_review ->> 'price_error',
                        'message', 'Source price or per-area unit lacks consistent total-price evidence; review the original record') end,
                case when area_reported is not null and (
                    area_value is null or area_value <= 0
                    or area_value >= 10000000000000000::numeric
                ) then
                    jsonb_build_object('field', 'area', 'code', 'INVALID_AREA', 'message', 'Expected a positive finite area within the supported range') end,
                case when value_review ->> 'area_error' is not null then
                    jsonb_build_object('field', 'area', 'code', value_review ->> 'area_error',
                        'message', 'Extreme source area lacks reliable matching area evidence; dimensions alone do not confirm the listed area') end,
                case when bedrooms_reported is not null and (
                    bedrooms_value is null or bedrooms_value < 0 or bedrooms_value <> trunc(bedrooms_value)
                    or bedrooms_value > 2147483647
                ) then
                    jsonb_build_object('field', 'bedrooms', 'code', 'INVALID_BEDROOMS', 'message', 'Expected a nonnegative integer or null') end
            ), '$[*] ? (@ != null)'
        ) as error_details
    from enriched t
), conflicting_keys as (
    select listing_fact_key
    from evaluated
    where jsonb_array_length(error_details) = 0
    group by listing_fact_key
    having count(distinct raw_payload::text) > 1
), ranked as (
    select
        e.*,
        row_number() over (
            partition by e.listing_fact_key, e.payload_key
            order by e.loaded_at, e.source_file, e.source_record_index
        ) as duplicate_rank,
        c.listing_fact_key is not null as has_conflict
    from evaluated e
    left join conflicting_keys c using (listing_fact_key)
)
select
    listing_fact_key,
    source_key,
    source_name,
    source_listing_id,
    crawl_run_id,
    location_key,
    listing_url,
    title,
    description,
    transaction_type,
    property_type_code,
    price_type,
    price_value,
    area_value,
    bedrooms_value,
    bedrooms_source,
    province_reported,
    district_reported,
    ward_reported,
    province_name,
    district_name,
    ward_name,
    ward_current_hints,
    address_reported,
    address_system,
    address_clean,
    address_source,
    published_date,
    scraped_at,
    (scraped_at at time zone 'Asia/Ho_Chi_Minh')::date as crawl_date,
    source_file,
    source_record_index,
    raw_payload,
    loaded_at,
    duplicate_rank,
    case when has_conflict then error_details || jsonb_build_array(
        jsonb_build_object('field', 'listing_fact_key', 'code', 'CONFLICTING_DUPLICATE',
            'message', 'Different records share the same source, listing ID and crawler run ID')
    ) else error_details end as error_details
from ranked

{% endmacro %}
