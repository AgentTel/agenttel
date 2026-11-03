        """Hitting ``_max_consecutive_failures`` transitions the agent to ERROR.

        Shrinks the threshold so the test exercises the *mechanism* rather
        than pinning the production default — bumping the default
        shouldn't trip this test.
        """
        agent._max_consecutive_failures = 3  # shrink for test speed
        for i in range(agent._max_consecutive_failures - 1):
        # Crossing the threshold triggers ERROR
        assert agent._consecutive_failures == agent._max_consecutive_failures
