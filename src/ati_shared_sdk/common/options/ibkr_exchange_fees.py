"""Conditional stock/ETF fee rows from IBKR's individual official venue tables.

Rates are signed (rebates negative). Unsupported auctions, book paths and
participant conditions remain unknown; this is not a universal SMART bound.
"""
from decimal import Decimal as N

VENUE_URLS = {
    'AMEX':'AMEXoptfee.php','BATS':'BATSoptfee.php','BOX':'BOXoptfee.php','C2':'C2optfee.php',
    'CBOE':'CBOEoptfee.php','EDGX':'EDGXoptfee.php','GEMINI':'GEMINIoptfee.php','IEX':'IEXoptfee.php',
    'ISE':'ISEoptfee.php','MERCURY':'mercury-opt-fee.php','MEMX':'MEMXoptfee.php','MX2':'MX2optfee.php',
    'MIAX':'MIAXoptfee.php','PEARL':'pearl-fee.php','EMERALD':'emerald-fee.php','NASDAQOM':'NASDAQOMoptfee.php',
    'BX':'NASDAQBXoptfee.php','ARCA':'PCXoptfee.php','PHLX':'PHLXoptfee.php','SAPPHIRE':'SAPPHIREoptfee.php',
}


def exchange_rate(config, query, symbol, quantity):
    venue = query.venue or config.direct_venue
    domain = 'https://investors.interactivebrokers.com' if venue in {'NASDAQOM','ARCA'} else 'https://www.interactivebrokers.com'
    source = domain + '/en/accounts/fees/' + VENUE_URLS[venue] if venue in VENUE_URLS else 'https://www.interactivebrokers.com/en/pricing/commissions-options.php'
    def unknown(code='EXCHANGE_EXECUTION_CONDITIONS_UNKNOWN'):
        return None, source, [code]
    if config.plan == 'UNKNOWN':
        return unknown('PRICING_PLAN_UNKNOWN')
    if config.plan == 'LITE':
        return unknown('LITE_SURCHARGE_SCHEDULE_NOT_RESOLVED')
    if not venue or config.customer_class == 'UNKNOWN' or query.order_kind == 'UNKNOWN' or query.auction != 'NONE':
        return unknown()
    # A rate independent of liquidity can still be known without guessing the
    # future maker/taker side. Otherwise both alternatives remain explicit.
    def pair(remove, add):
        if query.liquidity == 'REMOVE': return N(remove), source, []
        if query.liquidity == 'ADD': return N(add), source, []
        return (N(remove), source, []) if N(remove) == N(add) else unknown()
    customer = config.customer_class
    public = customer == 'PUBLIC_CUSTOMER'
    professional = customer == 'PROFESSIONAL_CUSTOMER'
    firm = customer == 'FIRM'
    mm = customer == 'MARKET_MAKER'
    penny = query.penny
    complex_order = query.order_kind == 'COMPLEX'
    special = symbol in {'SPY','QQQ','IWM'}
    contra = query.counterparty_class
    contra_known = contra not in {None,'UNKNOWN'}
    contra_public = contra == 'PUBLIC_CUSTOMER'
    if venue == 'AMEX':
        if public: return pair('0','0')
        if penny is None: return unknown()
        return pair('0.49' if penny and firm else ('0.50' if penny else '0.85'),
                    '0.49' if penny and firm else ('0.50' if penny else '0.85'))
    if venue == 'BATS':
        if penny is None: return unknown()
        if complex_order:
            if public:
                if not contra_known: return unknown()
                return pair('0' if contra_public else ('-0.40' if penny else '-0.80'),
                            '0' if contra_public else ('-0.40' if penny else '-0.80'))
            return pair('0.50' if penny else '0.90','0.50' if penny else '0.90')
        if public: return pair('0.48' if penny else '0.85','-0.25' if penny else '-1.05')
        return pair('0.50' if penny else '1.15',
                    ('-0.25' if professional else '-0.26') if penny else ('-0.65' if professional else '-0.30'))
    if venue == 'C2':
        if penny is None: return unknown()
        if complex_order:
            if penny: return pair('0.47' if public else '0.48','-0.35' if public else '0.20')
            if query.underlying_kind != 'STOCK': return unknown('NONPENNY_COMPLEX_ETF_SCOPE_UNRESOLVED')
            return pair('0.83' if public else '0.88','-0.75' if public else '-0.60')
        if symbol in {'SPY','QQQ','IWM','SLV','AAPL'}:
            return pair('0.40' if public else '0.50','-0.42' if public else '-0.20')
        if query.underlying_kind == 'ETF' or penny:
            return pair('0.43' if public else '0.50','-0.42' if public else '-0.36')
        if query.underlying_kind != 'STOCK': return unknown()
        return pair('0.85' if public else '0.93','-0.80' if public else '-0.65')
    if venue == 'BX':
        if complex_order: return unknown('COMPLEX_VENUE_CONDITIONS_UNRESOLVED')
        if symbol in {'AAPL','SPY','QQQ','IWM'}:
            return pair('0.33' if public else '0.50','-0.30' if public else '-0.12')
        if penny is None: return unknown()
        return pair(('0.40' if penny else '0.79') if public else ('0.50' if penny else '1.25'),
                    ('-0.30' if penny else '-1.10') if public else ('-0.12' if penny else '0.45'))
    if venue == 'BOX':
        if penny is None or not contra_known or contra == 'FIRM': return unknown()
        if public:
            if contra_public: return pair('0','0')
            if penny and special and complex_order and contra in {'PROFESSIONAL_CUSTOMER','BROKER_DEALER'}:
                return unknown('EXCHANGE_SCHEDULE_NA')
            if complex_order: return pair('-0.50' if penny else '-0.90','-0.50' if penny else '-0.90')
            return pair('0.10' if special and penny else ('-0.20' if penny else '-0.50'),'0')
        if customer in {'PROFESSIONAL_CUSTOMER','BROKER_DEALER'}:
            if contra_public:
                rate='0.50' if penny else ('0.98' if complex_order else '0.95')
                return pair(rate,rate)
            return pair('0.50' if penny else ('1' if complex_order else '0.85'),'-0.30' if complex_order else '0.15')
        return unknown('PARTICIPANT_MAPPING_UNRESOLVED')
    if venue == 'EDGX':
        if penny is None: return unknown()
        if complex_order:
            if not contra_known: return unknown()
            if contra_public:
                rate='0' if public else ('0.50' if penny else '1.10')
                return pair(rate,rate)
            return pair(('-0.39' if penny else '-0.75') if public else ('0.47' if penny else '0.75'),
                        ('-0.39' if penny else '-0.75') if public else '0.10')
        if public: return pair('-0.01','-0.01')
        rate='0.45' if penny and firm else ('0.48' if penny else '0.75')
        return pair(rate,rate)
    if venue in {'GEMINI','MEMX','MX2','IEX','PEARL'} and complex_order:
        return unknown('COMPLEX_VENUE_CONDITIONS_UNRESOLVED')
    if venue == 'NASDAQOM':
        if penny is None or complex_order: return unknown('NASDAQOM_COMPLEX_OR_CLASSIFICATION_UNRESOLVED')
        return pair(('0.49' if penny else '0.85') if public or professional else ('0.50' if penny else '1.25'),
                    ('-0.20' if penny else '-0.80') if public or professional else ('-0.10' if penny else '0.45'))
    if venue == 'ARCA':
        if penny is None or query.venue_routed is None: return unknown('ARCA_ROUTING_SURCHARGE_UNKNOWN')
        surcharge = N('0.61' if penny else '1.21') if query.venue_routed else N('0')
        if complex_order:
            if not contra_known or public: return unknown('ARCA_PUBLIC_COMPLEX_TREATMENT_UNKNOWN')
            if professional:
                rate=N('0') if contra_public else N('-0.39' if penny else '-0.75')
            else:
                rate=N('0.50' if penny else '0.85')
            remove, add = rate, rate
        else:
            remove=N(('0.49' if penny else '0.85') if public else (('0.50' if penny else '1.10') if professional else ('0.50' if penny else '1.20')))
            add=N(('-0.25' if penny else '-0.75') if public or professional else ('-0.28' if penny else '0'))
        credit=N('0.05') if symbol in {'GBTC','BTC','BITB','ETH','ETHW','ETHE'} else N('0')
        return pair(str(remove+surcharge-credit),str(add+surcharge-credit))
    if venue == 'GEMINI':
        if penny is None: return unknown()
        return pair(('0.44' if special else '0.48') if penny and public else ('0.85' if public else ('0.50' if penny else '0.99')),
                    ('-0.35' if penny else '-0.80') if public else ('-0.20' if penny else '-0.25'))
    if venue == 'IEX':
        if query.venue_routed is None: return unknown('EXCHANGE_ROUTED_STATUS_UNKNOWN')
        if query.venue_routed:
            if penny is None: return unknown()
            return pair('1.20' if penny else '1.63','1.20' if penny else '1.63')
        if penny is None: return unknown()
        if penny:
            return pair('0.34' if public else ('0.45' if mm else '0.40'),
                        '-0.32' if public else ('-0.28' if professional else ('-0.22' if mm else '-0.26')))
        if not contra_known: return unknown()
        if contra_public: return pair('0' if public else '0.95','0' if public else '0.95')
        return pair('-0.85' if public else '0.25','-0.70' if public else '0')
    if venue == 'ISE':
        if penny is None: return unknown()
        if complex_order:
            if public: return pair('0','0')
            return pair('0.50' if penny else '1.15',('0.20' if mm else '0.10') if penny else '0.20')
        return pair(('0.39' if penny else '1') if public else ('0.46' if penny else '1.25'),
                    ('0' if penny else '-1') if public else ('0.18' if penny else '0.70'))
    if venue == 'MERCURY':
        if penny is None: return unknown()
        if public:
            return pair('-0.02' if penny and special and not complex_order else '0','0')
        if complex_order:
            return pair('0.35' if penny else '0.85','0.35' if penny else '0.85')
        return pair('0.35' if penny else '1.10','0.50' if penny else '1.25')
    if venue == 'MEMX':
        if penny is None: return unknown()
        return pair(('0.46' if penny else '0.85') if public else ('0.50' if penny else '1.22'),
                    ('-0.49' if penny else '-1.19') if public else ('-0.40' if penny else '-0.70'))
    if venue == 'MX2':
        if query.venue_routed is None: return unknown('EXCHANGE_ROUTED_STATUS_UNKNOWN')
        if query.venue_routed:
            if penny is None: return unknown()
            return pair('1.20' if penny else '1.63','1.20' if penny else '1.63')
        if penny is None: return unknown()
        return pair((('-0.21' if special else '-0.48') if penny else '-0.92') if public else ('0.50' if penny else '0.94'),
                    ('-0.28' if penny else '-0.65') if public else ('0.50' if penny else '0.95'))
    if venue == 'MIAX':
        if public: return pair('0','0')
        if penny is None: return unknown()
        if complex_order and not contra_known: return unknown()
        rate=N('0.47' if penny else '0.75')+(N('0.12') if complex_order and contra_public else N('0'))
        return pair(str(rate),str(rate))
    if venue == 'PEARL':
        if penny is None: return unknown()
        if penny and public and contra_public: return unknown('EXCHANGE_SCHEDULE_NA')
        if public: return pair(('0.46' if symbol=='SPY' else '0.48') if penny else '0.85','-0.25' if penny else '-1.19')
        if penny and not contra_known and query.liquidity != 'REMOVE': return unknown()
        return pair('0.50' if penny else '1.23',('-0.22' if contra_public else '-0.25') if penny else '-0.55')
    if venue == 'EMERALD':
        if penny is None: return unknown()
        # Public complex orders can leg into the Simple book with distinct
        # fees; that unobserved book path is not guessed from a BAG order.
        if complex_order:
            if public: return unknown('COMPLEX_BOOK_PATH_UNKNOWN')
            if not contra_known: return unknown()
            take=N('0.50' if penny else '0.88')+(N('0.12') if contra_public else N('0'))
            make=take if contra_public else N('0.20')
            return pair(str(take),str(make))
        if public:
            if penny and special:
                if contra in {None,'UNKNOWN','MARKET_MAKER'} and query.liquidity != 'REMOVE':
                    return unknown('AFFILIATED_MARKET_MAKER_STATUS_UNKNOWN')
                return pair('0.50','-0.45')
            return pair('0.50' if penny else '0.85','-0.43' if penny else '-0.85')
        if not penny and not contra_known: return unknown()
        return pair('0.50' if penny else ('1.10' if contra_public else '1.05'),'-0.25')
    if venue == 'PHLX':
        if penny is None or complex_order: return unknown('PHLX_LISTING_OR_COMPLEX_SURCHARGE_SCOPE_UNRESOLVED')
        if symbol not in {'SPY','QQQ','IWM','AAPL'}: return unknown('MULTI_LISTED_STATUS_UNKNOWN')
        if symbol == 'SPY': return pair('0.41' if public else '0.48','0')
        rate='0' if public else ('0.48' if penny else '0.75')
        return pair(rate,rate)
    if venue == 'SAPPHIRE':
        if penny is None or not contra_known: return unknown()
        if public:
            if contra_public: return pair('0','0')
            if special: return pair('-0.25' if complex_order else '-0.19','-0.36' if complex_order else '-0.30')
            return pair(('-0.54' if penny else '-0.98') if complex_order else ('-0.48' if penny else '-0.92'),
                        ('-0.34' if penny else '-0.71') if complex_order else ('-0.28' if penny else '-0.65'))
        if special: return pair('0.50','0.20')
        surcharge=N('0.12') if complex_order and contra_public else N('0')
        return pair(str(N('0.50' if penny else '0.94')+surcharge),str(N('0.50' if penny else '0.95')+surcharge))
    if venue == 'CBOE':
        if complex_order or penny is None: return unknown('CBOE_COMPLEX_OR_CLASSIFICATION_UNRESOLVED')
        processing=N('0.0025')
        if public:
            if query.liquidity == 'REMOVE' and config.routing=='SMART': return unknown('SMART_STEP_UP_SURCHARGE_UNKNOWN')
            if query.underlying_kind=='UNKNOWN' and quantity>=100: return unknown('ETF_ORDER_SIZE_CATEGORY_UNKNOWN')
            remove=N('0.18') if query.underlying_kind=='ETF' and quantity>=100 else N('0')
            return pair(str(remove+processing),str(processing))
        base=N(('0.43' if firm else '0.47') if penny else ('0.70' if firm else '0.75'))
        marketing=N('0.25' if penny else '0.70') if mm else N('0')
        return pair(str(base+processing+marketing),str(base+processing+marketing))
    return unknown('EXCHANGE_RATE_RULE_UNRESOLVED')
