def announce():
    """Records are public the moment they land. Under max composition this cannot shorten another rule's delay."""
    def sees(fact, seat, run):
        return fact["tick"]
    return {"sees": sees}
