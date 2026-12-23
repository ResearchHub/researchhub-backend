from rest_framework.throttling import UserRateThrottle


class AskQuestionThrottle(UserRateThrottle):
    scope = "ask_pool_question"
    rate = "10/day"


class GiveThrottle(UserRateThrottle):
    scope = "give_to_pool"
    rate = "60/hour"


class ProposeThrottle(UserRateThrottle):
    scope = "propose_pool_study"
    rate = "10/day"
